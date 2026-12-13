"""Супервизор оболочки GUI: Electron как дочерний процесс демона.

Оболочка (окно + трей) — отдельный процесс; с демоном она общается
только по HTTP: супервизор передаёт адрес API через переменную
окружения ``ORCH_API_URL``. Модуль умеет запускать оболочку, следить за
ней, перезапускать при падении (с окном рестартов и шторм-паузой) и по
остановке демона гасить всё дочернее дерево процесса.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path


def resolve_shell_command(shell_exe: str = "") -> tuple[list[str], Path | None]:
    """Команда запуска оболочки: (argv, cwd).

    Явный ``shell_exe`` из [gui] побеждает в любом режиме: запуск по
    указанному пути, cwd не нужен (``None``). Frozen-билд: оболочка из
    ``_runtime/shell``, затем прежние варианты ``ZapretShell/ZapretShell.exe``
    и ``ZapretShell.exe`` рядом с демоном. Dev: ``[<project_root>/shell/node_modules/.bin/
    electron.cmd, "."]`` c cwd=``<project_root>/shell``; project_root —
    ``orch.infra.config.project_root()``.
    """
    from orch.infra.config import project_root

    explicit = (shell_exe or "").strip()
    if explicit:
        return [explicit], None
    if getattr(sys, "frozen", False):
        runtime = getattr(sys, "_MEIPASS", None)
        if runtime is not None:
            packaged = Path(runtime) / "shell" / "ZapretAuto.UI.exe"
            if packaged.is_file():
                return [str(packaged)], None
        exe_dir = Path(sys.executable).resolve().parent
        unpacked = exe_dir / "ZapretShell" / "ZapretShell.exe"
        if unpacked.is_file():
            return [str(unpacked)], None
        return [str(exe_dir / "ZapretShell.exe")], None  # старая плоская укладка
    root = project_root()
    electron_cmd = root / "shell" / "node_modules" / ".bin" / "electron.cmd"
    return [str(electron_cmd), "."], root / "shell"


def _kill_tree(proc: subprocess.Popen) -> None:
    """Гасит дерево процесса и ждёт его смерти не дольше 5 с.

    Windows: ``taskkill /T /F /PID`` (Electron плодит детей — renderer,
    gpu; kill по pid оставил бы сирот). Иначе: ``terminate()`` и, если не
    помогло за 5 с, ``kill()``. Уже мёртвый процесс — no-op.
    """
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
            )
        except Exception:
            pass  # pid мог умереть между poll и taskkill — не страшно
    else:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=5.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
        proc.wait(timeout=5.0)
    except Exception:
        pass  # дальше процесс умрёт/зависнет без нас — stop уже запрошен


def run_shell(
    stop_event: threading.Event,
    api_url: str,
    *,
    command: list[str] | None = None,
    cwd: Path | None = None,
    poll: float = 1.0,
    restart_window: float = 60.0,
    max_restarts: int = 3,
    backoff: tuple[float, ...] = (1.0, 2.0, 4.0),
    storm_pause: float = 30.0,
    log: Callable[[str], None] = print,
) -> int:
    """Запускает оболочку и живёт с ней до ``stop_event``. Возврат — всегда 0.

    Оболочке в окружение добавляется ``ORCH_API_URL=api_url``. Падение
    (любой выход без запроса остановки) — перезапуск: не больше
    ``max_restarts`` за ``restart_window`` секунд, считая от первого
    рестарта в окне; при превышении — шторм-пауза ``storm_pause`` и сброс
    счётчика. Пауза между рестартами — ``backoff[i]`` (последний элемент
    для всех рестартов дальше). Каждый запуск и каждая остановка
    логируются (код выхода — тоже).

    Исключение запуска (файла нет): лог, одна повторная попытка через
    ``backoff[0]``; если и она не удалась — супервизор больше не мешает:
    демон продолжает жить (API/движок), ждём ``stop_event`` и выходим.

    Остановка: ``stop_event`` взведён — гасим дерево процесса (см.
    ``_kill_tree``), дожидаемся смерти и возвращаем 0.
    """
    if command is None:
        command, cwd = resolve_shell_command()
    env = dict(os.environ)
    env["ORCH_API_URL"] = api_url
    # Маркер для оболочки: этот экземпляр породил демон; без маркера
    # (закреп/ярлык) оболочка не претендует на Electron-лок и только
    # просит показать окно первого.
    env["ORCH_SHELL_FROM_DAEMON"] = "1"
    log(f"оболочка: супервизор стартует, команда={command}, cwd={cwd}")

    window_start: float | None = None  # monotonic-время первого рестарта в окне
    restarts_in_window = 0

    def _spawn() -> subprocess.Popen | None:
        """Запуск оболочки с одной повторной попыткой. None = не вышло."""
        try:
            return subprocess.Popen(command, cwd=cwd, env=env)
        except Exception as exc:
            first_delay = backoff[0] if backoff else 1.0
            log(f"оболочка: запуск не удался ({exc!r}) — повтор через {first_delay} c")
            if stop_event.wait(first_delay):
                return None
            try:
                return subprocess.Popen(command, cwd=cwd, env=env)
            except Exception as exc_retry:
                log(f"оболочка: повторный запуск не удался ({exc_retry!r}) — жду остановки демона")
                return None

    while not stop_event.is_set():
        proc = _spawn()
        if proc is None:
            break  # оболочку не поднять: демон живёт headless до остановки
        log(f"оболочка: запущена, pid={proc.pid}")
        while True:
            if stop_event.wait(poll):
                _kill_tree(proc)
                log(f"оболочка: остановлена демоном, код выхода={proc.returncode}")
                return 0
            exit_code = proc.poll()
            if exit_code is None:
                continue
            log(f"оболочка: упала, код выхода={exit_code}")
            break  # к логике рестарта

        now = time.monotonic()
        if window_start is None or now - window_start > restart_window:
            window_start = now  # первое падение в новом окне
            restarts_in_window = 0
        if restarts_in_window >= max_restarts:
            log(
                f"оболочка: шторм рестартов ({restarts_in_window} за "
                f"{restart_window} c) — пауза {storm_pause} c и сброс счётчика"
            )
            if stop_event.wait(storm_pause):
                return 0
            window_start = None
            restarts_in_window = 0
        else:
            restarts_in_window += 1
            delay = backoff[min(restarts_in_window - 1, len(backoff) - 1)] if backoff else 0.0
            log(f"оболочка: перезапуск #{restarts_in_window} через {delay} c")
            if stop_event.wait(delay):
                return 0

    # Сюда — stop_event уже взведён или оболочку не поднять повторно:
    # оба случая ждут остановки демона (никакого выхода «мимо» стопа).
    while not stop_event.wait(poll):
        pass
    return 0


__all__ = ["resolve_shell_command", "run_shell"]
