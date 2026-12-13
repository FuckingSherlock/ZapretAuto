"""Пользовательский список игровых серверов + каркас автообнаружения.

Контракт — ``docs/probe-driven-learning.md`` §5 («Обнаружение игровых
серверов»):

- первичный признак игрового сервера — **процесс-инициатор** (per-process
  атрибуция патченного winws2, ``docs/process-attribution.md``);
- порт назначения — игровой порт из профиля игры и НЕ 443/80 (там живёт весь
  остальной мир: лобби/матчмейкинг учатся как обычный TLS-хост);
- найденный IP дописывается в **пользовательский** список
  ``data/lists/user/game-servers.ipset`` — он виден и правится через API
  (``GET/POST/DELETE /api/game-servers``), а читает его генерация lua: IP
  попадают в ``ORCH_GAME_IP_RANGES`` (per-IP hostkey UDP-игр,
  ``docs/hostkey-granularity.md`` §5) и в группу ``game`` для
  ``[direct_first]``.

Списков игровых процессов и портов в коде НЕТ: и профиль процесса, и наборы
портов приходят из секции ``[game]`` config.toml (``infra/config.py`` →
``AppConfig.game_*``). Пустой ``processes`` = обнаружение выключено, поведение
прежнее.

Модуль без побочных эффектов на импорте и без FastAPI/runners: сервисный слой
зовёт ``classify_game_server``/``add_entry`` из своей точки (см.
``service/commands.py::_note_game_server``).
"""

from __future__ import annotations

import ipaddress
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from orch.infra import config as _config
from orch.infra.layout import get_lists_user_dir
from orch.infra.logger import log

#: Имя файла в пользовательском каталоге списков (``data/lists/user``).
GAME_SERVERS_FILE_NAME = "game-servers.ipset"
#: Шапка файла: это пользовательский список (правится руками/API), не артефакт.
GAME_SERVERS_HEADER = (
    "# game servers (group \"game\", docs/probe-driven-learning.md §5)\n"
    "# Пользовательский список: правится в UI/API (GET/POST/DELETE /api/game-servers).\n"
    "# Строки — IPv4/IPv6 или CIDR. Автообнаруженные серверы дописываются сюда же.\n"
)
#: Предел числа строк, которые вообще разбираются (защита от гигантского файла).
MAX_ENTRIES = 20000

_RANGE_RE = re.compile(r"^(\d{1,5})\s*-\s*(\d{1,5})$")


def game_servers_path() -> Path:
    """Путь пользовательского списка: ``data/lists/user/game-servers.ipset``."""
    return Path(get_lists_user_dir()) / GAME_SERVERS_FILE_NAME


# ─────────────────────────────────────────────────────────────────────────
# Файл списка: чтение/запись/правки (атомарно, как exclude-endpoints.ipset)
# ─────────────────────────────────────────────────────────────────────────


def normalize_entry(value: Any) -> str:
    """Строка списка -> канонический вид (IP или CIDR); ``ValueError`` на мусор.

    Одиночный адрес нормализуется через ``ip_address`` (``::1``, ``1.2.3.4``),
    сеть — через ``ip_network(strict=False)`` (``10.0.0.1/24`` -> ``10.0.0.0/24``).
    """
    text = str(value if value is not None else "").strip()
    if not text:
        raise ValueError("Пустая строка: ожидается IP или CIDR")
    if "/" in text:
        try:
            return str(ipaddress.ip_network(text, strict=False))
        except ValueError as exc:
            raise ValueError(f"Невалидная подсеть {text!r}: {exc}") from exc
    try:
        return str(ipaddress.ip_address(text))
    except ValueError as exc:
        raise ValueError(f"Невалидный IP {text!r}: {exc}") from exc


def _skippable(ip: str) -> bool:
    """Loopback/unspecified в список не пишем (как ``core/process_rules``).

    Понимает и одиночный адрес, и CIDR (у сети проверяется адрес сети).
    """
    text = str(ip or "").strip()
    try:
        if "/" in text:
            network = ipaddress.ip_network(text, strict=False)
            return network.is_loopback or network.is_unspecified
        addr = ipaddress.ip_address(text)
    except ValueError:
        return True
    return addr.is_unspecified or addr.is_loopback


def render_entries(entries: Iterable[str]) -> str:
    """Текст файла: шапка + сортированные уникальные строки (детерминированно)."""
    unique: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        text = str(entry).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        unique.append(text)
    return GAME_SERVERS_HEADER + "".join(f"{text}\n" for text in sorted(unique))


def read_entries(path: str | Path | None = None) -> list[str]:
    """Строки списка без комментариев/пустых (мусор молча пропускается)."""
    target = Path(path) if path is not None else game_servers_path()
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    entries: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        entries.append(line)
        if len(entries) >= MAX_ENTRIES:
            break
    return entries


def write_entries(entries: Iterable[str], path: str | Path | None = None) -> Path:
    """Атомарно перезаписывает список (tmp + ``os.replace``); каталоги создаёт."""
    target = Path(path) if path is not None else game_servers_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(render_entries(entries))
    os.replace(tmp, target)
    return target


def ensure_file(path: str | Path | None = None) -> Path:
    """Создаёт список (только шапку), если его нет; возвращает путь."""
    target = Path(path) if path is not None else game_servers_path()
    if not target.is_file():
        write_entries((), target)
    return target


def add_entry(value: Any, path: str | Path | None = None) -> bool:
    """Дописывает IP/CIDR в список; ``True`` — файл изменён, ``False`` — уже был.

    ``ValueError`` на мусор (сервис отдаёт 400).
    """
    entry = normalize_entry(value)
    if _skippable(entry):
        return False
    entries = read_entries(path)
    if entry in entries:
        return False
    write_entries([*entries, entry], path)
    return True


def remove_entry(value: Any, path: str | Path | None = None) -> bool:
    """Удаляет IP/CIDR из списка; ``True`` — файл изменён, ``False`` — не было."""
    entry = normalize_entry(value)
    entries = read_entries(path)
    remaining = [item for item in entries if item != entry]
    if len(remaining) == len(entries):
        return False
    write_entries(remaining, path)
    return True


# ─────────────────────────────────────────────────────────────────────────
# Профиль игры из [game] и классификатор «это игровой сервер»
# ─────────────────────────────────────────────────────────────────────────


def normalize_process(value: Any) -> str:
    """Имя/путь процесса -> basename exe в нижнем регистре (как в policies)."""
    raw = str(value if value is not None else "").strip().strip('"').strip("'")
    return raw.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()


def _port_ranges(tokens: Iterable[str]) -> list[tuple[int, int]]:
    """Токены портов ``"N"`` / ``"N-M"`` -> список диапазонов (мусор пропускается)."""
    ranges: list[tuple[int, int]] = []
    for token in tokens or ():
        text = str(token).strip()
        if not text:
            continue
        match = _RANGE_RE.match(text)
        if match:
            lo, hi = int(match.group(1)), int(match.group(2))
        else:
            try:
                lo = hi = int(text)
            except (TypeError, ValueError):
                continue
        if hi < lo:
            lo, hi = hi, lo
        ranges.append((max(1, lo), min(hi, 65535)))
    return ranges


def _port_in(tokens: Iterable[str], port: Any) -> bool:
    try:
        value = int(port)
    except (TypeError, ValueError):
        return False
    return any(lo <= value <= hi for lo, hi in _port_ranges(tokens))


@dataclass(frozen=True, slots=True)
class GameProfile:
    """Профиль игры из ``[game]``: процессы-инициаторы + игровые порты."""

    processes: tuple[str, ...] = ()
    ports: tuple[str, ...] = ()
    exclude_ports: tuple[str, ...] = ("443", "80")

    @property
    def enabled(self) -> bool:
        """Обнаружение включено только при непустых processes И ports."""
        return bool(self.processes) and bool(self.ports)

    def is_process(self, name: Any) -> bool:
        """Процесс-инициатор входит в профиль игры (basename, нижний регистр)."""
        return bool(name) and normalize_process(name) in self.processes

    def is_game_port(self, port: Any) -> bool:
        """Порт назначения — игровой: из ports и НЕ из exclude_ports."""
        return _port_in(self.ports, port) and not _port_in(self.exclude_ports, port)


def profile_from_config(cfg: Any = None) -> GameProfile:
    """``AppConfig.game_*`` -> ``GameProfile`` (терпимо: ошибка = выключено)."""
    try:
        config = cfg if cfg is not None else _config.get_config()
    except Exception as exc:
        log(f"game-servers: конфиг недоступен ({exc}), обнаружение выключено", "WARNING")
        return GameProfile()
    return GameProfile(
        processes=tuple(
            normalize_process(item) for item in (getattr(config, "game_processes", ()) or ())
            if normalize_process(item)
        ),
        ports=tuple(str(item) for item in (getattr(config, "game_ports", ()) or ())),
        exclude_ports=tuple(
            str(item) for item in (getattr(config, "game_exclude_ports", ()) or ())
        ),
    )


def is_game_server(
    process: Any,
    dst_port: Any,
    *,
    profile: GameProfile | None = None,
    cfg: Any = None,
) -> bool:
    """Чистая функция: (имя процесса игры, порт назначения) -> «это игровой сервер»."""
    resolved = profile if profile is not None else profile_from_config(cfg)
    if not resolved.enabled:
        return False
    return resolved.is_process(process) and resolved.is_game_port(dst_port)


def classify_game_server(
    process: Any,
    dst_port: Any,
    remote_ip: Any,
    *,
    profile: GameProfile | None = None,
    cfg: Any = None,
) -> str | None:
    """Вернуть нормализованный IP игрового сервера (или ``None`` — не игровой).

    Чистая функция без записи на диск: решение принимается по
    (процесс-инициатор, порт назначения), а IP — это то, что нужно дописать в
    ``game-servers.ipset``. Невалидный/локальный IP — ``None``. Запись файла —
    ``add_entry`` (сервисный слой) или :class:`GameServerCollector`.
    """
    if not is_game_server(process, dst_port, profile=profile, cfg=cfg):
        return None
    text = str(remote_ip if remote_ip is not None else "").strip()
    if not text:
        return None
    try:
        entry = str(ipaddress.ip_address(text))
    except ValueError:
        return None
    return None if _skippable(entry) else entry


class GameServerCollector:
    """Точка вызова обнаружения: дедуп в памяти + дописывание новых IP в список.

    Один экземпляр живёт в сервисном слое и вызывается из обработчика
    per-process атрибуции (``service/commands.py::_on_output``). Уже виденные
    IP кэшируются в памяти: на каждую строку лога файл не читается. Профиль
    читается один раз в конструкторе (``profile_from_config``); фича выключена
    -> ``note()`` сразу возвращает ``None`` (никаких файловых операций).
    """

    #: Предел кэша виденных IP (дальше — полная очистка, как в lua-кэшах движка).
    CACHE_MAX = 4096

    def __init__(
        self,
        profile: GameProfile | None = None,
        path: str | Path | None = None,
    ) -> None:
        self._profile = profile if profile is not None else profile_from_config()
        self._path = Path(path) if path is not None else game_servers_path()
        self._lock = threading.RLock()
        self._seen: set[str] = set()
        self.added: list[str] = []

    @property
    def profile(self) -> GameProfile:
        return self._profile

    @property
    def enabled(self) -> bool:
        return self._profile.enabled

    def note(self, process: Any, dst_port: Any, remote_ip: Any) -> str | None:
        """Отметить поток: вернуть IP, если он впервые дописан в список.

        Ошибки записи не выходят наружу (обнаружение вспомогательное и не
        должно ронять разбор лога): они логируются и дают ``None``.
        """
        if not self.enabled:
            return None
        entry = classify_game_server(
            process, dst_port, remote_ip, profile=self._profile
        )
        if entry is None:
            return None
        with self._lock:
            if entry in self._seen:
                return None
            if len(self._seen) >= self.CACHE_MAX:
                self._seen.clear()
            self._seen.add(entry)
        try:
            changed = add_entry(entry, self._path)
        except (OSError, ValueError) as exc:
            log(f"game-servers: не удалось дописать {entry}: {exc}", "WARNING")
            with self._lock:
                self._seen.discard(entry)
            return None
        if not changed:
            return None
        with self._lock:
            self.added.append(entry)
        log(
            f"game-servers: обнаружен сервер {entry} "
            f"(процесс {normalize_process(process)}, порт {dst_port})",
            "INFO",
        )
        return entry

    def reset_cache(self) -> None:
        """Сбросить кэш виденных IP (например, после ручной чистки списка)."""
        with self._lock:
            self._seen.clear()


__all__ = [
    "GAME_SERVERS_FILE_NAME",
    "GAME_SERVERS_HEADER",
    "GameProfile",
    "GameServerCollector",
    "MAX_ENTRIES",
    "add_entry",
    "classify_game_server",
    "ensure_file",
    "game_servers_path",
    "is_game_server",
    "normalize_entry",
    "normalize_process",
    "profile_from_config",
    "read_entries",
    "remove_entry",
    "render_entries",
    "write_entries",
]
