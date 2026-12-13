"""Мини-логгер приложения (замена log.log из zapretgui).

Семантика вызовов донора: ``log(message, "DEBUG"|"INFO"|"WARNING"|"ERROR")``
из orchestra_runner/managers/workflow-ов. Пишет построчно в
``data/orch-app.log`` и дублирует в stdout. DEBUG попадает в журнал только
в verbose-режиме (как в zapretgui: ``ORCH_VERBOSE_LOGS=1`` либо флаг
``--verbose-log``).
"""

from __future__ import annotations

import os
import sys
import threading
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any

from orch.infra.config import data_dir

LOG_FILE_NAME = "orch-app.log"

VERBOSE_LOG_ENV = "ORCH_VERBOSE_LOGS"
_VERBOSE_LOG_FLAGS = {"--verbose-log", "--debug-log", "--diag-log"}

_LOCK = threading.RLock()
_HANDLE: Any = None


def get_log_file_path() -> Path:
    return data_dir() / LOG_FILE_NAME


def _is_verbose_logging_enabled() -> bool:
    env_value = os.environ.get(VERBOSE_LOG_ENV)
    if env_value is not None and str(env_value).strip() != "":
        return str(env_value).strip().lower() in {"1", "true", "yes", "on"}
    return any(str(arg).strip().lower() in _VERBOSE_LOG_FLAGS for arg in sys.argv[1:])


def _should_emit_level(level: str) -> bool:
    # Как в доноре: DEBUG/DIAG не пишутся без verbose-режима.
    return level != "DEBUG" or _is_verbose_logging_enabled()


def _open_handle_locked() -> Any:
    global _HANDLE
    log_path = get_log_file_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _HANDLE = open(log_path, "a", encoding="utf-8", errors="replace")
    return _HANDLE


def log(message: Any, level: str = "INFO", component: str | None = None) -> None:
    """Пишет строку в data/orch-app.log и дублирует в stdout.

    Подпись и семантика вызовов — как у ``log.log`` из zapretgui
    (``log(msg)``, ``log(msg, "DEBUG")``, ``log(msg, "INFO", component)``).
    Ошибка журналирования никогда не роняет вызывающую логику.
    """
    try:
        level_norm = str(level or "INFO").strip().upper() or "INFO"
        if not _should_emit_level(level_norm):
            return
        prefix = f"[{component}][{level_norm}]" if component else f"[{level_norm}]"
        line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {prefix} {message}\n"
        with _LOCK:
            handle = _HANDLE
            if handle is None or getattr(handle, "closed", False):
                handle = _open_handle_locked()
            handle.write(line)
            handle.flush()
        sys.stdout.write(line)
        sys.stdout.flush()
    except Exception:
        # Лог не должен ломать работу приложения (в доноре это fallback-логгер).
        pass


def log_exception(e: BaseException, context: str = "") -> None:
    """Как log.log_exception: сообщение + traceback в журнал."""
    try:
        msg = f"Exception in {context}: {e}" if context else str(e)
        log(f"{msg}\n{traceback.format_exc()}", "ERROR")
    except Exception:
        pass


def close_log() -> None:
    """Закрывает файл журнала (переоткроется лениво при следующей записи)."""
    global _HANDLE
    with _LOCK:
        handle = _HANDLE
        _HANDLE = None
        if handle is not None and not getattr(handle, "closed", False):
            try:
                handle.close()
            except Exception:
                pass


__all__ = [
    "LOG_FILE_NAME",
    "close_log",
    "get_log_file_path",
    "log",
    "log_exception",
]
