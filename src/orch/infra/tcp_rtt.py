"""Пассивный TCP RTT Windows: только EStats конкретного открытого соединения.

Вызовы синхронные, предназначены для фонового сборщика. Нет сокетов, DNS,
глобальных переключателей или запроса повышения привилегий. Сбор Path, если
его пришлось включить, живёт до закрытия соединения: выключением можно
обнулить счётчики другого наблюдателя.
"""

from __future__ import annotations

import ctypes as ct
from dataclasses import dataclass
from ipaddress import ip_address
import socket
import struct
import sys


_DWORD = ct.c_uint32
_PTR = ct.c_void_p
_ERROR_INSUFFICIENT_BUFFER = 122
_OWNER_MODULE_CONNECTIONS = 7
_ESTABLISHED = 5
_ESTATS_PATH = 3

# tcpmib.h: DWORD dwNumEntries, 4 байта выравнивания и массив
# MIB_TCP[6]ROW_OWNER_MODULE. После PID — liCreateTimestamp (FILETIME)
# и 16 ULONGLONG OwningModuleInfo, которые не читаем. Адреса, scope и
# младшее слово порта в сетевом порядке. В IPv6 State идёт ПОСЛЕ адресов.
_TABLE_HEADER = struct.Struct("<I4x")
_OWNER4 = struct.Struct("<I4sI4sIIq128x")
_OWNER6 = struct.Struct("<16sII16sIIIIq128x")
# Get/SetPerTcp[6]ConnectionEStats принимают не OWNER_MODULE, а MIB_TCP[6]ROW:
# в обоих семействах State идёт первым и нет PID.
_ROW4 = struct.Struct("<I4sI4sI")
_ROW6 = struct.Struct("<I16sII16sII")


class _PathRod(ct.Structure):
    """tcpestats.h: TCP_ESTATS_PATH_ROD_v0, 40 ULONG, единица SumRtt — мс."""

    _fields_ = [
        ("before_sum", _DWORD * 31),
        ("SumRtt", _DWORD),
        ("CountRtt", _DWORD),
        ("after_count", _DWORD * 7),
    ]


@dataclass(frozen=True, slots=True)
class _Flow:
    af: int
    local: bytes
    local_port: int
    remote: bytes
    remote_port: int
    local_scope: int | None
    remote_scope: int | None


@dataclass(slots=True)
class TcpRttHandle:
    """Снимок без системного дескриптора. Используется одним сборщиком."""

    pid: int
    _created: int
    _flow: _Flow
    _row: bytes
    _sum_ms: int
    _count: int
    _invalid: bool = False


def _endpoint(ip: str, port: int, version: int) -> tuple[bytes, int, int | None]:
    addr = ip_address(ip)
    if addr.version != version or addr.is_unspecified or not 1 <= port <= 65535:
        raise ValueError("invalid TCP endpoint")
    scope = getattr(addr, "scope_id", None)
    return addr.packed, socket.htons(port), socket.htonl(int(scope)) if scope else None


def _load_api():
    if sys.platform != "win32":
        return None
    try:
        api = ct.WinDLL("iphlpapi.dll", use_last_error=True)
        table = api.GetExtendedTcpTable
        table.restype = _DWORD
        table.argtypes = [_PTR, ct.POINTER(_DWORD), ct.c_int32, _DWORD, _DWORD, _DWORD]
        for protocol in ("Tcp", "Tcp6"):
            get = getattr(api, f"GetPer{protocol}ConnectionEStats")
            get.restype = _DWORD
            get.argtypes = [_PTR, _DWORD] + [_PTR, _DWORD, _DWORD] * 3
            set_ = getattr(api, f"SetPer{protocol}ConnectionEStats")
            set_.restype = _DWORD
            set_.argtypes = [_PTR, _DWORD, _PTR, _DWORD, _DWORD, _DWORD]
        return api
    except (AttributeError, OSError):
        return None


def _owners(api, af: int):
    # Один вызов в обычном случае. Ограничиваем рост и число повторов,
    # если между запросами таблица TCP меняется.
    size = _DWORD(65536)
    layout = _OWNER4 if af == socket.AF_INET else _OWNER6
    for _ in range(3):
        if not _TABLE_HEADER.size <= size.value <= 16 * 1024 * 1024:
            break
        buf = ct.create_string_buffer(size.value)
        rc = api.GetExtendedTcpTable(buf, ct.byref(size), 0, af, _OWNER_MODULE_CONNECTIONS, 0)
        if rc == _ERROR_INSUFFICIENT_BUFFER:
            continue
        if rc:
            break
        (count,) = _TABLE_HEADER.unpack_from(buf)
        end = _TABLE_HEADER.size + count * layout.size
        if end > min(size.value, len(buf)):
            break
        return layout.iter_unpack(memoryview(buf)[_TABLE_HEADER.size:end])
    raise OSError("TCP owner table unavailable")


def _match(api, flow: _Flow) -> tuple[int, int, bytes] | None:
    match = None
    ipv4 = flow.af == socket.AF_INET
    for item in _owners(api, flow.af):
        if ipv4:
            state, local, lp, remote, rp, pid, created = item
        else:
            local, ls, lp, remote, rs, rp, state, pid, created = item
            if flow.local_scope not in (None, ls) or flow.remote_scope not in (None, rs):
                continue
        # Старшие 16 бит DWORD порта не участвуют в идентичности строки.
        lp, rp = lp & 0xFFFF, rp & 0xFFFF
        if (
            state != _ESTABLISHED or local != flow.local or remote != flow.remote
            or lp != flow.local_port or rp != flow.remote_port
        ):
            continue
        if match is not None or not pid or created <= 0:
            return None
        if ipv4:
            row = _ROW4.pack(state, local, lp, remote, rp)
        else:
            row = _ROW6.pack(state, local, ls, lp, remote, rs, rp)
        match = pid, created, row
    return match


def _read(api, af: int, row: bytes, *, enable: bool = False) -> tuple[int, int]:
    get = api.GetPerTcpConnectionEStats if af == socket.AF_INET else api.GetPerTcp6ConnectionEStats
    # TCP_ESTATS_PATH_RW_v0.EnableCollection — BOOLEAN (один байт, не BOOL).
    rw = ct.c_ubyte()
    rod = _PathRod()
    buf = ct.create_string_buffer(row, len(row))
    rc = get(buf, _ESTATS_PATH, ct.byref(rw), 0, 1, None, 0, 0, ct.byref(rod), 0, ct.sizeof(rod))
    if rc:
        raise OSError(rc, "GetPerTcpConnectionEStats")
    if rw.value == 1:
        return rod.SumRtt, rod.CountRtt
    # Даже успешный Get с EnableCollection=FALSE возвращает неопределённые данные.
    if not enable or rw.value != 0:
        raise OSError("TCP Path collection disabled")
    set_ = api.SetPerTcpConnectionEStats if af == socket.AF_INET else api.SetPerTcp6ConnectionEStats
    rw.value = 1
    rc = set_(buf, _ESTATS_PATH, ct.byref(rw), 0, 1, 0)
    if rc:
        raise OSError(rc, "SetPerTcpConnectionEStats")
    return _read(api, af, row)


class TcpRttProvider:
    def __init__(self) -> None:
        self._api = _load_api()

    def begin(
        self, family: int, local_ip: str, local_port: int, remote_ip: str,
        remote_port: int, pid: int | None = None,
    ) -> TcpRttHandle | None:
        """Найти единственную строку по полному кортежу и снять исходные счётчики."""
        if self._api is None:
            return None
        if family in (4, socket.AF_INET):
            af, version = socket.AF_INET, 4
        elif family in (6, socket.AF_INET6):
            af, version = socket.AF_INET6, 6
        else:
            return None
        try:
            local, lp, ls = _endpoint(local_ip, local_port, version)
            remote, rp, rs = _endpoint(remote_ip, remote_port, version)
            flow = _Flow(af, local, lp, remote, rp, ls, rs)
            owner = _match(self._api, flow)
            if owner is None or (pid is not None and owner[0] != pid):
                return None
            actual_pid, created, row = owner
            total, count = _read(self._api, af, row, enable=True)
            return TcpRttHandle(actual_pid, created, flow, row, total, count)
        except (OSError, ValueError, TypeError, OverflowError, ct.ArgumentError):
            return None

    def sample(self, handle: TcpRttHandle | None) -> float | None:
        """Средний RTT (мс) только за новый интервал, без повторного учёта ACK."""
        if handle is None or handle._invalid or self._api is None:
            return None
        try:
            total, count = _read(self._api, handle._flow.af, handle._row)
            elapsed = total - handle._sum_ms
            samples = count - handle._count
            if elapsed < 0 or samples < 0 or (elapsed and not samples):
                # Сброс/переполнение: не связываем разные поколения соединения.
                handle._invalid = True
                return None
            handle._sum_ms, handle._count = total, count
            if not samples or not elapsed:
                return None
            # Даже тот же процесс мог успеть переоткрыть тот же TCP-кортеж.
            if _match(self._api, handle._flow) != (handle.pid, handle._created, handle._row):
                handle._invalid = True
                return None
            return elapsed / samples
        except (OSError, ct.ArgumentError):
            handle._invalid = True
            return None
