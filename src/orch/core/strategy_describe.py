# -*- coding: utf-8 -*-
"""Расшифровка номеров стратегий движка (обратная сторона strategy_numbering).

Фидбек живой машины: в логе видно «🔒 LOCKED: host = strategy 129», но что это
за техника — непонятно. Хелпер по тексту РАБОЧЕЙ копии конфига
(``user/lua/circular-config.runtime.txt`` — её собирает
``orchestra_runner._write_runtime_config`` → ``runtime_config.build_orchestra_runtime_config``)
находит фактическую строку ``--lua-desync=…`` под нужным номером.

Нумерация — ровно та, что расставляет движку ``strategy_numbering.
renumber_circular_strategies`` (и приоры через ``apply_strategy_permutation``):
счётчик ``:strategy=N`` сбрасывается на ``--new``, на каждой строке
``--lua-desync=circular…`` (она сама не нумеруется) и на новой
группе ``--payload=…``. В рабочей копии теги уже расставлены — парсер
читает их как есть, а не пересчитывает.

Определение блока (askey): профиль (между ``--new``) с ``--filter-l7=<proto>``
однозначен; профиль без l7 — первый TCP-профиль с портом 443 считается tls,
с портом 80 — http; ключ самой circular-строки (``key=tls``/``key=quic``/…)
уточняет блок внутри профиля. ``key=white_sni`` — отдельная группа TLS-профиля:
своего лог-тега у неё нет, поэтому она относится к tls (в отображении это
видно по подписи блока).

ЧЕСТНОСТЬ: внутри одного профиля circular-групп может быть несколько, и номер
в них повторяется (счётчик сбрасывается на каждой circular-строке). Движок
логирует ТОЛЬКО номер, без группы, поэтому при нескольких кандидатах хелпер
возвращает первый и сообщает их количество (``candidates``) — в отображении
это помечается, а не замалчивается. Если блок вообще не определился
(в конфиге нет фильтров-подсказок), кандидаты ищутся среди записей с
неизвестным askey — с той же пометкой в подписи блока.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional

from orch.core.strategy_numbering import strip_strategy_tags

# Имя рабочей копии конфига (создаёт orchestra_runner).
RUNTIME_CONFIG_NAME = "circular-config.runtime.txt"

# Строка-маркер circular-группы: так же, как в strategy_numbering._CIRCULAR_RE.
RE_CIRCULAR = re.compile(r"^--lua-desync=(?:circular|circular_quality)(?::|$)", re.IGNORECASE)
RE_STRATEGY_TAG = re.compile(r":strategy=(\d+)")
# key=<протокол> внутри параметров circular-строки.
RE_CIRCULAR_KEY = re.compile(r"(?:^|:)key=([A-Za-z0-9_]+)")

# Единая таблица имён профилей — синхронизирована с
# locked_strategies_manager.PROTO_TO_ASKEY (tест сверяет равенство).
# «udp» в логе — это общий UDP-профиль, в askey-терминологии проекта = quic.
PROTO_TO_ASKEY: dict[str, str] = {
    "tls": "tls",
    "http": "http",
    "udp": "quic",
    "quic": "quic",
    "discord": "discord",
    "wireguard": "wireguard",
    "mtproto": "mtproto",
    "dns": "dns",
    "stun": "stun",
    "unknown": "unknown",
}


def normalize_askey(proto: object) -> str:
    """Нормализация лог-тега/askey к askey проекта («UDP» → quic, регистр)."""
    value = str(proto or "").strip().lower()
    return PROTO_TO_ASKEY.get(value, value)


@dataclass(frozen=True)
class StrategyEntry:
    """Одна нумерованная стратегия из рабочей копии конфига."""

    askey: Optional[str]  # tls/http/quic/…; None — блок не определился
    strategy_no: int
    line: str  # полная строка конфига (с тегом :strategy=N)
    scope: str  # подпись блока: «circular key=tls · filter-tcp=443»


@dataclass(frozen=True)
class StrategyInfo:
    """Расшифровка номера для UI: краткая строка + полная в тултип."""

    askey: str
    strategy_no: int
    line: str  # полная строка --lua-desync=…
    brief: str  # человекочитаемая расшифровка (аргументы, не простыня)
    scope: str  # откуда взят блок
    candidates: int  # сколько разных строк под этим номером в блоке (1 = точно)

    @property
    def tooltip(self) -> str:
        """Текст тултипа: полная строка + источник + пометка неоднозначности."""
        scope = self.scope or "блок не определён"
        text = f"Стратегия {self.strategy_no} · блок {self.askey} ({scope})\n{self.line}"
        if self.candidates > 1:
            text += (
                f"\n⚠ Номер {self.strategy_no} встречается в блоке {self.candidates} раз "
                f"(разные circular/payload-группы) — движок логирует только номер, "
                f"показан первый вариант."
            )
        return text


# ==== Чтение рабочей копии конфига ===============================================


def runtime_config_path() -> str:
    """Путь рабочей копии конфига (``user/lua/circular-config.runtime.txt``)."""
    from orch.infra.layout import APPLICATION_PATHS

    return os.path.join(str(APPLICATION_PATHS.user_lua_dir), RUNTIME_CONFIG_NAME)


def load_runtime_config_text(path: Optional[str] = None) -> str:
    """Текст рабочей копии конфига; отсутствие файла — пустая строка (не падаем)."""
    target = path or runtime_config_path()
    try:
        with open(target, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


# ==== Парсер блоков и нумерации ==================================================


def _profile_askey(l7: Optional[str], tcp: Optional[str], udp: Optional[str]) -> Optional[str]:
    """askey профиля между --new: по --filter-l7 / портам (443→tls, 80→http)."""
    if l7:
        return normalize_askey(l7)
    if tcp:
        ports = {p.strip() for p in str(tcp).split(",") if p.strip()}
        if any(p == "443" or p.startswith("443-") or p.endswith("-443") for p in ports):
            return "tls"
        if any(p == "80" or p.startswith("80-") or p.endswith("-80") for p in ports):
            return "http"
    if udp:
        # Общий UDP-профиль (filter-udp + generic udp) — в askey-терминологии quic
        return "quic"
    return None


def _resolve_scope_askey(
    scope_key: Optional[str], l7: Optional[str], tcp: Optional[str], udp: Optional[str]
) -> Optional[str]:
    """askey circular-группы: ключ строки (key=…), иначе профиль.

    ``key=white_sni`` — группа TLS-профиля без своего лог-тега → tls.
    """
    if scope_key:
        key = scope_key.strip().lower()
        if key in PROTO_TO_ASKEY:
            return PROTO_TO_ASKEY[key]
        if key == "white_sni":
            return "tls"
    return _profile_askey(l7, tcp, udp)


def _scope_label(scope_key: Optional[str], l7: Optional[str], tcp: Optional[str], udp: Optional[str]) -> str:
    parts: list[str] = []
    if scope_key:
        parts.append(f"circular key={scope_key}")
    elif l7:
        parts.append(f"circular (key пуст)")
    else:
        parts.append("circular (key пуст)")
    if l7:
        parts.append(f"filter-l7={l7}")
    if tcp:
        parts.append(f"filter-tcp={tcp}")
    if udp:
        parts.append(f"filter-udp={udp}")
    return " · ".join(parts)


@lru_cache(maxsize=8)
def _parse_entries_cached(content: str) -> tuple[StrategyEntry, ...]:
    """Парсер контента с кэшем по тексту (пересборка конфига = новый текст)."""
    entries: list[StrategyEntry] = []
    profile_l7: Optional[str] = None
    profile_tcp: Optional[str] = None
    profile_udp: Optional[str] = None
    scope_key: Optional[str] = None
    scope_askey: Optional[str] = None
    scope_label = ""

    for raw in content.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped == "--new" or stripped.startswith("--new="):
            # Новый профиль: фильтры и текущая circular-группа сбрасываются
            profile_l7 = profile_tcp = profile_udp = None
            scope_key = None
            scope_askey = None
            scope_label = ""
            continue
        if stripped.startswith("--filter-l7="):
            profile_l7 = stripped.split("=", 1)[1]
            continue
        if stripped.startswith("--filter-tcp="):
            profile_tcp = stripped.split("=", 1)[1]
            continue
        if stripped.startswith("--filter-udp="):
            profile_udp = stripped.split("=", 1)[1]
            continue
        if RE_CIRCULAR.match(stripped):
            # Начало нумерованной группы: счётчик движка здесь сбрасывается
            m = RE_CIRCULAR_KEY.search(stripped)
            scope_key = m.group(1) if m else None
            scope_askey = _resolve_scope_askey(scope_key, profile_l7, profile_tcp, profile_udp)
            scope_label = _scope_label(scope_key, profile_l7, profile_tcp, profile_udp)
            continue
        if stripped.startswith("--lua-desync=") and ":strategy=" in stripped:
            for tag in RE_STRATEGY_TAG.findall(stripped):
                entries.append(
                    StrategyEntry(
                        askey=scope_askey,
                        strategy_no=int(tag),
                        line=stripped,
                        scope=scope_label or "circular (key пуст)",
                    )
                )
    return tuple(entries)


def parse_strategy_entries(content: Optional[str] = None, *, path: Optional[str] = None) -> tuple[StrategyEntry, ...]:
    """Все нумерованные стратегии рабочей копии конфига (порядок строк сохранён)."""
    text = content if content is not None else load_runtime_config_text(path)
    if not text:
        return ()
    return _parse_entries_cached(text)


# ==== Расшифровка ================================================================


def format_strategy_brief(line: str, *, max_args: int = 3, max_len: int = 78) -> str:
    """Человекочитаемая расшифровка строки стратегии (полная строка — в тултипе).

    ``--lua-desync=fake:blob=fake_default_tls:tls_mod=rnd:repeats=11:tcp_ack=-66000``
    → ``fake:blob=fake_default_tls:tls_mod=rnd:repeats=11:…``: имя desync-функции
    и первые аргументы (главное отличие техник), без сырой простыни. Тег
    ``:strategy=N`` срезается; несколько ``--lua-desync=`` на строке — «(+N)».
    """
    text = strip_strategy_tags(str(line or "")).strip()
    if not text:
        return ""
    segments = [seg for seg in re.split(r"\s+(?=--)", text) if seg.strip()]
    desyncs = [seg for seg in segments if seg.startswith("--lua-desync=")]
    if not desyncs:
        brief = text
    else:
        parts = desyncs[0][len("--lua-desync="):].split(":")
        func = parts[0]
        args = [p for p in parts[1:] if p]
        brief = func
        if args:
            brief = f"{func}:" + ":".join(args[:max_args])
            if len(args) > max_args:
                brief += ":…"
        extra = len(desyncs) - 1
        if extra > 0:
            brief += f" (+{extra})"
    if len(brief) > max_len:
        brief = brief[: max_len - 1].rstrip(":") + "…"
    return brief


def describe_strategy_info(
    askey: object,
    strategy_no: object,
    *,
    content: Optional[str] = None,
    path: Optional[str] = None,
) -> Optional[StrategyInfo]:
    """Расшифровка (askey, номер) — None, если блок/номер в конфиге не найден.

    Кандидаты ищутся в circular-группах блока askey; если блок не определился
    при разборе, добираем записи с askey=None. Несколько разных строк под одним
    номером — честно помечаем (``candidates``), показываем первую.
    """
    try:
        number = int(str(strategy_no).strip())
    except (TypeError, ValueError):
        return None
    key = normalize_askey(askey)
    entries = parse_strategy_entries(content, path=path)
    if not entries:
        return None
    candidates = [e for e in entries if e.strategy_no == number and e.askey == key]
    if not candidates:
        # Блок не определился по конфигу — не врём, берём неопределённые и метим
        candidates = [e for e in entries if e.strategy_no == number and e.askey is None]
    if not candidates:
        return None
    unique: dict[str, StrategyEntry] = {}
    for entry in candidates:
        unique.setdefault(entry.line, entry)
    first = next(iter(unique.values()))
    scope = first.scope if first.askey is not None else f"{first.scope} · блок не определён"
    return StrategyInfo(
        askey=key,
        strategy_no=number,
        line=first.line,
        brief=format_strategy_brief(first.line),
        scope=scope,
        candidates=len(unique),
    )


def describe_strategy(
    askey: object,
    strategy_no: object,
    *,
    content: Optional[str] = None,
    path: Optional[str] = None,
) -> Optional[str]:
    """Короткая расшифровка номера стратегии в блоке askey (None — не нашли)."""
    info = describe_strategy_info(askey, strategy_no, content=content, path=path)
    return info.brief if info else None


def strategy_line(
    askey: object,
    strategy_no: object,
    *,
    content: Optional[str] = None,
    path: Optional[str] = None,
) -> Optional[str]:
    """Полная строка конфига под номером (для тултипа/диагностики)."""
    info = describe_strategy_info(askey, strategy_no, content=content, path=path)
    return info.line if info else None


__all__ = [
    "PROTO_TO_ASKEY",
    "RE_CIRCULAR",
    "RUNTIME_CONFIG_NAME",
    "StrategyEntry",
    "StrategyInfo",
    "describe_strategy",
    "describe_strategy_info",
    "format_strategy_brief",
    "load_runtime_config_text",
    "normalize_askey",
    "parse_strategy_entries",
    "runtime_config_path",
    "strategy_line",
]
