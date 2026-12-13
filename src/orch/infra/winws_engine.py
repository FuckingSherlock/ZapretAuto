"""Управление движком winws2: подтверждение запуска, остановка, hup-reload.

Copy-out из донора zapretgui (тег 21.1.7.313), БЕЗ изменения логики:

* ``winws_runtime/engine/process_control.py`` — остановка (мягкий сигнал
  ``Global\\winws2_sig_<pid>_term`` -> TerminateProcess), hup-reload
  списков, чужие процессы не трогаются;
* ``winws_runtime/engine/startup.py`` — подтверждение запуска по строке
  ``windivert initialized`` + settle-окно ошибок Lua;
* фрагмент ``platforms/windows/process_probe.py`` — строгий снимок
  процессов через Toolhelp (ProcessSnapshotError - platforms.base);
* ``winws_runtime/runtime/system_ops.py`` — только reload-аналог:
  сигнал hup всем живым winws2 из нашего зеркала (зависимости config
  заменены на ``orch.infra.layout``).

Контракт имён для ядра (orch.core.orchestra_runner): stop_process,
wait_process_exit, READY_MARKER, DEFAULT_READY_TIMEOUT_SECONDS,
DEFAULT_SETTLE_SECONDS, reload_own_engine_lists_runtime.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
from ctypes import wintypes
from dataclasses import dataclass
from typing import Iterable

from orch.infra import winapi
from orch.infra.logger import log
from orch.infra.layout import APPLICATION_PATHS

# === Снимок процессов (copy-out: platforms/windows/process_probe.py + platforms/base.ProcessSnapshotError) ===

class ProcessSnapshotError(OSError):
    """The system refused to list the processes. A refusal, not "there are no processes"."""


TH32CS_SNAPPROCESS = 0x00000002
TH32CS_SNAPMODULE = 0x00000008
TH32CS_SNAPMODULE32 = 0x00000010
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

_ERROR_BAD_LENGTH = 24
_MAX_MODULE_NAME32 = 255


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * wintypes.MAX_PATH),
    ]


class MODULEENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("th32ModuleID", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("GlblcntUsage", wintypes.DWORD),
        ("ProccntUsage", wintypes.DWORD),
        ("modBaseAddr", ctypes.POINTER(ctypes.c_byte)),
        ("modBaseSize", wintypes.DWORD),
        ("hModule", ctypes.c_void_p),
        ("szModule", wintypes.WCHAR * (_MAX_MODULE_NAME32 + 1)),
        ("szExePath", wintypes.WCHAR * wintypes.MAX_PATH),
    ]


if hasattr(ctypes, "WinDLL"):
    # Приватный экземпляр WinDLL, а не глобальный ctypes.windll.kernel32:
    # windll кэширует функции процессно-глобально, и argtypes на них может
    # перезаписать любой другой модуль со СВОИМ классом PROCESSENTRY32W —
    # тогда byref(наша структура) падает с TypeError
    # ("expected LP_PROCESSENTRY32W instance instead of pointer to PROCESSENTRY32W").
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _CreateToolhelp32Snapshot = _kernel32.CreateToolhelp32Snapshot
    _CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _CreateToolhelp32Snapshot.restype = wintypes.HANDLE

    _Process32FirstW = _kernel32.Process32FirstW
    _Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _Process32FirstW.restype = wintypes.BOOL

    _Process32NextW = _kernel32.Process32NextW
    _Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _Process32NextW.restype = wintypes.BOOL

    _Module32FirstW = _kernel32.Module32FirstW
    _Module32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
    _Module32FirstW.restype = wintypes.BOOL

    _Module32NextW = _kernel32.Module32NextW
    _Module32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
    _Module32NextW.restype = wintypes.BOOL

    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = [wintypes.HANDLE]
    _CloseHandle.restype = wintypes.BOOL
else:  # pragma: no cover - import safety for non-Windows environments
    _CreateToolhelp32Snapshot = None
    _Process32FirstW = None
    _Process32NextW = None
    _Module32FirstW = None
    _Module32NextW = None
    _CloseHandle = None


_UNINSTALL_KEY_PATHS = (
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
    r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
)


def iter_process_names_winapi() -> list[str]:
    """Перечисляет имена процессов напрямую через Toolhelp Snapshot."""
    return [name for _, name in iter_process_records_winapi()]


def iter_process_records_winapi_strict() -> list[tuple[int, str]]:
    """Пары (pid, имя процесса); при отказе снимка бросает ProcessSnapshotError.

    Нужна там, где по списку принимается решение «останавливать больше нечего»:
    пустой список из-за сбоя снимка нельзя принимать за отсутствие процессов.
    """
    if (
        _CreateToolhelp32Snapshot is None
        or _Process32FirstW is None
        or _Process32NextW is None
        or _CloseHandle is None
    ):
        raise ProcessSnapshotError("Toolhelp API недоступен")

    ctypes.set_last_error(0)
    snapshot = _CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID_HANDLE_VALUE:
        raise ProcessSnapshotError(
            f"CreateToolhelp32Snapshot failed with Windows error {ctypes.get_last_error()}"
        )

    records: list[tuple[int, str]] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ctypes.set_last_error(0)
        if not _Process32FirstW(snapshot, ctypes.byref(entry)):
            raise ProcessSnapshotError(
                f"Process32FirstW failed with Windows error {ctypes.get_last_error()}"
            )

        while True:
            name = str(entry.szExeFile or "").strip()
            if name:
                records.append((int(entry.th32ProcessID), name))
            if not _Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        _CloseHandle(snapshot)

    return records


def iter_process_records_winapi() -> list[tuple[int, str]]:
    """Перечисляет пары (pid, имя процесса) напрямую через Toolhelp Snapshot.

    Нестрогий вариант для диагностики: при отказе снимка возвращает пустой
    список. Для решений об остановке использовать строгий вариант выше.
    """
    try:
        return iter_process_records_winapi_strict()
    except ProcessSnapshotError:
        return []


# === Остановка/сигналы движка (copy-out: winws_runtime/engine/process_control.py) ===

"""Остановка процессов движка с подтверждением выхода.

Здесь нет ни одной паузы «на всякий случай». Подтверждением служит сигнал
Windows на хэндле процесса: он приходит, когда процесс действительно
завершился и система закрыла его хэндлы, включая хэндл драйвера WinDivert.
Замер на живой Windows: 25 перезапусков winws2 подряд сразу после такого
сигнала прошли без единого сбоя, поэтому дополнительное ожидание не нужно.

Остановка мягкая, с жёстким запасным путём. Наши сборки winws и winws2 при
запуске создают именованные события Windows ``Global\\winws2_sig_<pid>_term``
и ``..._hup`` (префикс один и тот же у обоих exe). Событие «term» просит
движок выйти из цикла и завершиться самому — обычно за ~100 мс, с кодом 0.
Если события нет (старая сборка движка) или процесс не вышел за короткий
срок, остановка делается как раньше — через TerminateProcess. Событие «hup»
заставляет движок перечитать файлы списков (hostlist/ipset) без перезапуска.

Останавливаются только СВОИ процессы — те, чей полный путь к exe совпадает с
ожидаемым. Чужой winws (другая копия запрета) принадлежит не нам; убивать
его по одному только имени нельзя.
"""


import os
import subprocess
from dataclasses import dataclass
from typing import Iterable


# Код завершения при жёсткой остановке (запасной путь). У TerminateProcess
# по умолчанию код 1 — такой же, как у молчаливого падения winws, из-за чего
# принудительная остановка была неотличима от сбоя. Мягко остановленный
# движок выходит с кодом 0.
ENGINE_KILL_EXIT_CODE = 0x5A50

# Имена управляющих событий движка: ``Global\<префикс>_<pid>_<вид>``.
ENGINE_SIGNAL_PREFIX = "winws2_sig"
ENGINE_SIGNAL_TERM = "term"
ENGINE_SIGNAL_HUP = "hup"

# Сколько ждём выхода движка после сигнала «term», прежде чем убить его.
ENGINE_GRACEFUL_STOP_SECONDS = 2.0

_PROBE_ACCESS = winapi.PROCESS_QUERY_LIMITED_INFORMATION

_STOP_ACCESS = (
    winapi.PROCESS_TERMINATE
    | winapi.SYNCHRONIZE
    | winapi.PROCESS_QUERY_LIMITED_INFORMATION
)


def normalize_image_path(path: str) -> str:
    """Путь к exe в виде, пригодном для сравнения."""
    text = str(path or "").strip()
    if not text:
        return ""
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    elif text.startswith("\\??\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\??\\"):
        text = text[4:]
    try:
        text = os.path.abspath(text)
    except Exception:
        pass
    return os.path.normcase(text)


def wait_process_exit(process, timeout: float) -> bool:
    """Ждёт выхода процесса. True — выход подтверждён.

    ``Popen.wait(timeout)`` на Windows — это ``WaitForSingleObject`` на хэндле
    процесса: поток спит до самого события, без опроса.
    """
    try:
        process.wait(timeout=max(0.0, float(timeout)))
        return True
    except subprocess.TimeoutExpired:
        return False
    except Exception:
        try:
            return process.poll() is not None
        except Exception:
            return False


def engine_signal_name(pid: int, kind: str) -> str:
    """Имя управляющего события движка с данным номером процесса."""
    return f"Global\\{ENGINE_SIGNAL_PREFIX}_{int(pid)}_{kind}"


def send_engine_signal(pid: int, kind: str) -> bool:
    """Подаёт движку управляющий сигнал. True — сигнал доставлен.

    False — события нет (старая сборка движка или не движок) либо подать
    сигнал не удалось. Никогда не бросает исключений.
    """
    if not winapi.is_available():
        return False
    try:
        winapi.signal_named_event(engine_signal_name(pid, kind))
        return True
    except winapi.WinApiError as exc:
        if exc.code != winapi.ERROR_FILE_NOT_FOUND:
            log(f"Сигнал «{kind}» для PID={pid}: {exc}", "DEBUG")
    except Exception as exc:
        log(f"Сигнал «{kind}» для PID={pid}: {exc}", "DEBUG")
    return False


def _terminate(process) -> None:
    handle = getattr(process, "_handle", None)
    if handle is not None and winapi.is_available():
        try:
            winapi.terminate_process(int(handle), ENGINE_KILL_EXIT_CODE)
            return
        except winapi.WinApiError as exc:
            # 5 здесь означает, что процесс уже завершается сам.
            if exc.code != winapi.ERROR_ACCESS_DENIED:
                log(f"TerminateProcess для PID={getattr(process, 'pid', '?')}: {exc}", "DEBUG")
    process.terminate()


class AdoptedProcess:
    """Работающий движок, которого эта программа не запускала (по номеру процесса).

    Остаётся после самообновления, которое не трогало движок, и после выхода
    программы без остановки обхода. Умеет то же, что нужно от ``Popen`` для
    бесшовной передачи: ``pid``, ``poll``, ``wait``, ``terminate`` и хэндл.
    """

    def __init__(self, pid: int, handle: int) -> None:
        self.pid = int(pid)
        self._handle = int(handle)

    def poll(self):
        try:
            if not winapi.wait_for_handle(self._handle, 0.0):
                return None
            return winapi.get_exit_code(self._handle)
        except winapi.WinApiError:
            return None

    def wait(self, timeout: float | None = None):
        if not winapi.wait_for_handle(self._handle, 0xFFFFFFFE / 1000 if timeout is None else float(timeout)):
            raise subprocess.TimeoutExpired(f"pid {self.pid}", timeout)
        return self.poll()

    def terminate(self) -> None:
        winapi.terminate_process(self._handle, ENGINE_KILL_EXIT_CODE)

    def close(self) -> None:
        handle, self._handle = self._handle, 0
        if handle:
            winapi.close_handle(handle)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


def adopt_engine_process(pid: int, expected_exe_path: str) -> AdoptedProcess | None:
    """Взять работающий движок по номеру, если это именно ``expected_exe_path``."""
    if not winapi.is_available():
        return None
    try:
        handle = winapi.open_process(
            int(pid), winapi.SYNCHRONIZE | winapi.PROCESS_TERMINATE | winapi.PROCESS_QUERY_LIMITED_INFORMATION
        )
    except winapi.WinApiError as exc:
        log(f"Движок PID={pid} не открыт: {exc}", "DEBUG")
        return None
    try:
        image = winapi.query_image_path(handle)
    except winapi.WinApiError:
        image = ""
    if not image or normalize_image_path(image) != normalize_image_path(expected_exe_path):
        winapi.close_handle(handle)
        return None
    return AdoptedProcess(pid, handle)


def stop_process(process, *, timeout: float = 5.0) -> bool:
    """Завершает запущенный нами процесс. True — выход подтверждён.

    Сначала мягко: сигнал «term» движку и ожидание выхода до
    ``ENGINE_GRACEFUL_STOP_SECONDS``. Если сигнал не доставлен (старая сборка
    движка) или процесс не вышел за этот срок — TerminateProcess и ожидание
    на оставшееся время. Хэндл драйвера при любом выходе закрывает Windows.
    """
    if process is None:
        return True
    try:
        if process.poll() is not None:
            return True
    except Exception:
        pass

    remaining = float(timeout)
    pid = getattr(process, "pid", None)
    if pid and send_engine_signal(pid, ENGINE_SIGNAL_TERM):
        grace = min(ENGINE_GRACEFUL_STOP_SECONDS, max(0.0, remaining))
        if wait_process_exit(process, grace):
            return True
        log(f"PID={pid} не вышел за {grace:g} с после сигнала остановки, завершаем принудительно", "DEBUG")
        remaining = max(0.0, remaining - grace)

    try:
        _terminate(process)
    except Exception as exc:
        log(f"Не удалось завершить PID={getattr(process, 'pid', '?')}: {exc}", "WARNING")
    return wait_process_exit(process, remaining)


@dataclass(frozen=True, slots=True)
class EngineProcessRecord:
    pid: int
    name: str
    exe_path: str


@dataclass(frozen=True, slots=True)
class EngineStopResult:
    """Итог остановки своих процессов движка.

    ``stopped`` — выход подтверждён; ``failed`` — процесс наш, но не вышел за
    отведённое время или не дал себя завершить; ``foreign`` — winws из другой
    папки, мы его не трогали.
    """

    stopped: tuple[int, ...] = ()
    failed: tuple[int, ...] = ()
    foreign: tuple[EngineProcessRecord, ...] = ()
    snapshot_failed: bool = False

    @property
    def ok(self) -> bool:
        return not self.failed and not self.snapshot_failed


def _expected_by_name(expected_paths: Iterable[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in expected_paths:
        normalized = normalize_image_path(path)
        if not normalized:
            continue
        # Разделитель разбираем сами: путь Windows должен читаться одинаково
        # и на Windows, и в тестах на другой системе.
        name = normalized.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
        if name:
            result[name] = normalized
    return result


def list_engine_processes(names: Iterable[str]) -> list[tuple[int, str]]:
    """Процессы с указанными именами exe. Бросает ProcessSnapshotError."""
    wanted = {str(name or "").strip().lower() for name in names if str(name or "").strip()}
    if not wanted:
        return []
    return [
        (int(pid), name)
        for pid, raw_name in iter_process_records_winapi_strict()
        if (name := str(raw_name or "").strip().lower()) in wanted
    ]


def _wait_all_exited(handles: list[int], timeout: float) -> bool:
    """Ждёт выхода всех процессов разом одним общим сроком (по 64 за раз)."""
    all_exited = True
    for start in range(0, len(handles), winapi.MAXIMUM_WAIT_OBJECTS):
        chunk = handles[start:start + winapi.MAXIMUM_WAIT_OBJECTS]
        try:
            all_exited = winapi.wait_for_all_handles(chunk, timeout)
        except winapi.WinApiError as exc:
            log(f"Ожидание выхода процессов движка: {exc}", "WARNING")
            all_exited = False
        if not all_exited:
            break
    return all_exited


def _has_exited(handle: int) -> bool:
    try:
        return bool(winapi.wait_for_handle(handle, 0.0))
    except winapi.WinApiError:
        return False


def stop_engine_processes(expected_paths: Iterable[str], *, timeout: float = 5.0) -> EngineStopResult:
    """Завершает все процессы движка, запущенные из наших exe.

    Принадлежность проверяется по тому же хэндлу, через который процесс затем
    завершается: между проверкой и завершением номер процесса не может
    достаться другой программе. Сначала каждому своему процессу подаётся
    сигнал «term»; тех, кто не вышел за ``ENGINE_GRACEFUL_STOP_SECONDS``
    (или не принял сигнал), завершает TerminateProcess.
    """
    expected = _expected_by_name(expected_paths)
    if not expected:
        return EngineStopResult()

    try:
        candidates = list_engine_processes(expected.keys())
    except ProcessSnapshotError as exc:
        log(f"Не удалось получить список процессов: {exc}", "WARNING")
        return EngineStopResult(snapshot_failed=True)

    own_handles: dict[int, int] = {}
    signalled: list[int] = []
    failed: list[int] = []
    foreign: list[EngineProcessRecord] = []

    try:
        for pid, name in candidates:
            try:
                handle = winapi.open_process(pid, _STOP_ACCESS)
            except winapi.WinApiError as exc:
                if exc.code == winapi.ERROR_INVALID_PARAMETER:
                    continue  # процесс уже исчез
                # Не открылся — значит, проверить принадлежность нечем.
                # Считаем чужим: завершать без проверки пути нельзя.
                foreign.append(EngineProcessRecord(pid=pid, name=name, exe_path=""))
                log(f"Процесс {name} (PID {pid}) не открывается: {exc}", "DEBUG")
                continue

            keep_handle = False
            try:
                try:
                    image_path = normalize_image_path(winapi.query_image_path(handle))
                except winapi.WinApiError:
                    image_path = ""

                if image_path != expected[name]:
                    foreign.append(EngineProcessRecord(pid=pid, name=name, exe_path=image_path))
                    continue

                own_handles[pid] = handle
                keep_handle = True
                if send_engine_signal(pid, ENGINE_SIGNAL_TERM):
                    signalled.append(pid)
            finally:
                if not keep_handle:
                    winapi.close_handle(handle)

        # Мягкая остановка: ждём всех, кто принял сигнал, общим сроком.
        remaining = float(timeout)
        if signalled:
            grace = min(ENGINE_GRACEFUL_STOP_SECONDS, max(0.0, remaining))
            if not _wait_all_exited([own_handles[pid] for pid in signalled], grace):
                remaining = max(0.0, remaining - grace)

        # Жёсткая остановка — только тем, кто ещё жив.
        pending: list[int] = []
        for pid, handle in own_handles.items():
            if _has_exited(handle):
                continue
            try:
                winapi.terminate_process(handle, ENGINE_KILL_EXIT_CODE)
            except winapi.WinApiError as exc:
                # 5: процесс уже завершается — дождёмся его ниже.
                if exc.code != winapi.ERROR_ACCESS_DENIED:
                    log(f"TerminateProcess для PID={pid}: {exc}", "WARNING")
                    failed.append(pid)
                    continue
            pending.append(pid)

        stopped: list[int] = []
        all_exited = bool(pending) and _wait_all_exited([own_handles[pid] for pid in pending], remaining)
        for pid in own_handles:
            if pid in failed:
                continue
            if pid not in pending or all_exited or _has_exited(own_handles[pid]):
                stopped.append(pid)
            else:
                failed.append(pid)
    finally:
        for handle in own_handles.values():
            winapi.close_handle(handle)

    if stopped:
        log(f"Процессы движка завершены, выход подтверждён: PID={stopped}", "INFO")
    if failed:
        log(f"Процессы движка не завершились за {timeout:g} с: PID={failed}", "ERROR")
    for record in foreign:
        log(
            f"Чужой процесс {record.name} (PID {record.pid}, {record.exe_path or 'путь неизвестен'}) "
            "не тронут: он запущен не из папки программы",
            "DEBUG",
        )

    return EngineStopResult(
        stopped=tuple(stopped),
        failed=tuple(failed),
        foreign=tuple(foreign),
    )


def reload_engine_lists(expected_paths: Iterable[str]) -> int:
    """Просит каждый свой запущенный движок перечитать файлы списков.

    Подаёт сигнал «hup» тем процессам, чей полный путь к exe совпадает с
    ожидаемым (чужие winws не трогаются). Движок перечитывает hostlist/ipset
    при ближайшем пакете, перезапуск не нужен. Возвращает, сколько процессов
    приняли сигнал. Никогда не бросает исключений.
    """
    accepted = 0
    try:
        expected = _expected_by_name(expected_paths)
        if not expected:
            return 0
        candidates = list_engine_processes(expected.keys())
        for pid, name in candidates:
            try:
                handle = winapi.open_process(pid, _PROBE_ACCESS)
            except winapi.WinApiError:
                continue  # процесс исчез или не открывается: принадлежность не проверить
            try:
                try:
                    image_path = normalize_image_path(winapi.query_image_path(handle))
                except winapi.WinApiError:
                    continue
                if image_path != expected[name]:
                    continue
                if send_engine_signal(pid, ENGINE_SIGNAL_HUP):
                    accepted += 1
            finally:
                winapi.close_handle(handle)
    except Exception as exc:
        log(f"Не удалось сообщить движку о смене списков: {exc}", "DEBUG")
    return accepted


# === Подтверждение запуска (copy-out: winws_runtime/engine/startup.py) ===

"""Подтверждение запуска движка по его собственному выводу.

winws и winws2 печатают строку ``windivert initialized`` сразу после того,
как драйвер открыт и перехват начался. Это настоящее подтверждение запуска —
в отличие от прежнего правила «процесс прожил секунду, значит запустился»,
которое не знало ни про драйвер, ни про загрузку больших списков.

Вывод движка идёт в файл, а не в канал (pipe): движок, пишущий в канал,
встаёт или умирает, если программа перестала читать или закрылась, а режим
«выйти, оставив обход включённым» должен продолжать работать.

Строка печатается ДО загрузки Lua-скриптов, поэтому после неё есть короткое
окно ``settle``: если скрипты не загрузились, процесс умрёт именно в нём.
Окно — это ожидание на хэндле процесса: при смерти процесса оно прерывается
мгновенно, а не досыпает остаток.
"""


import time
from dataclasses import dataclass


READY_MARKER = b"windivert initialized"

# Окно после строки готовности, в котором проявляются ошибки Lua-скриптов.
DEFAULT_SETTLE_SECONDS = 0.35
# Сколько ждать строку готовности. Большие списки хостов и адресов грузятся
# до открытия драйвера, поэтому срок с запасом.
DEFAULT_READY_TIMEOUT_SECONDS = 15.0
# Окно для запуска без файла вывода: подтвердить готовность нечем, остаётся
# убедиться, что процесс не умер сразу.
DEFAULT_ALIVE_WINDOW_SECONDS = 1.0
_TAIL_TICK_SECONDS = 0.01

REASON_READY = "ready"
REASON_ALIVE_WITHOUT_MARKER = "alive_without_marker"
REASON_EXITED = "exited"
REASON_EXITED_AFTER_READY = "exited_after_ready"


@dataclass(frozen=True, slots=True)
class EngineStartOutcome:
    started: bool
    reason: str
    marker_seen: bool
    elapsed: float


class _OutputTail:
    """Дочитывает новые байты файла вывода и ищет в них строку готовности."""

    def __init__(self, path: str, marker: bytes):
        self._path = str(path or "")
        self._marker = bytes(marker)
        self._offset = 0
        self._carry = b""

    def marker_appeared(self) -> bool:
        if not self._path:
            return False
        try:
            with open(self._path, "rb") as stream:
                stream.seek(self._offset)
                chunk = stream.read()
        except OSError:
            return False
        if not chunk:
            return False
        self._offset += len(chunk)
        window = self._carry + chunk
        if self._marker in window:
            return True
        # Строка может лечь на границу двух чтений — держим хвост.
        keep = max(0, len(self._marker) - 1)
        self._carry = window[-keep:] if keep else b""
        return False


def wait_engine_ready(
    process,
    output_path: str,
    *,
    settle: float = DEFAULT_SETTLE_SECONDS,
    ready_timeout: float = DEFAULT_READY_TIMEOUT_SECONDS,
    alive_window: float = DEFAULT_ALIVE_WINDOW_SECONDS,
    marker: bytes = READY_MARKER,
    clock=time.monotonic,
) -> EngineStartOutcome:
    """Ждёт подтверждения, что движок запустился и не умер при инициализации."""
    started_at = clock()

    def _elapsed() -> float:
        return max(0.0, clock() - started_at)

    if not str(output_path or ""):
        if wait_process_exit(process, max(0.0, float(alive_window))):
            return EngineStartOutcome(False, REASON_EXITED, False, _elapsed())
        return EngineStartOutcome(True, REASON_ALIVE_WITHOUT_MARKER, False, _elapsed())

    tail = _OutputTail(output_path, marker)
    deadline = started_at + max(0.0, float(ready_timeout))
    marker_seen = False
    while True:
        if tail.marker_appeared():
            marker_seen = True
            break
        # Тик ожидания — это ожидание на хэндле процесса: смерть процесса
        # будит поток сразу, а не через остаток паузы.
        if wait_process_exit(process, _TAIL_TICK_SECONDS):
            # Процесс мог напечатать строку и умереть между двумя чтениями.
            marker_seen = tail.marker_appeared()
            return EngineStartOutcome(
                False,
                REASON_EXITED_AFTER_READY if marker_seen else REASON_EXITED,
                marker_seen,
                _elapsed(),
            )
        if clock() >= deadline:
            break

    if not marker_seen:
        # Процесс жив, но строки нет: сборка без этой строки или очень долгая
        # загрузка списков. Раньше такой запуск считался удачным по одной
        # лишь живости процесса — не делаем хуже, но сообщаем вызывающему.
        return EngineStartOutcome(True, REASON_ALIVE_WITHOUT_MARKER, False, _elapsed())

    if wait_process_exit(process, max(0.0, float(settle))):
        return EngineStartOutcome(False, REASON_EXITED_AFTER_READY, True, _elapsed())
    return EngineStartOutcome(True, REASON_READY, True, _elapsed())


# --- system_ops: reload-аналог (сигнал hup всем живым winws2 из зеркала) ---


def own_engine_exe_paths() -> list[str]:
    """Полные пути к winws2.exe, которым управляет это приложение (зеркалo data/engine)."""
    return [str(APPLICATION_PATHS.winws2_exe)]


def reload_own_engine_lists_runtime() -> int:
    """Просит свои запущенные winws перечитать файлы списков без перезапуска.

    Возвращает, сколько процессов приняли сигнал (0 — движок не запущен или
    это старая сборка без такой возможности). Это несколько системных вызовов,
    ожидания нет; ошибок наружу не бросает.
    """
    try:
        return int(reload_engine_lists(own_engine_exe_paths()))
    except Exception as e:
        log(f"Ошибка обновления списков в winws: {e}", "DEBUG")
        return 0
