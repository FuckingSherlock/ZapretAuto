"""Генератор lua-хука приоров групп целей (``data/lua/group_priors.lua``) — задача 3d.

Lua НЕ выполняется здесь — только генерация текста. Файл подключается к движку
через ``--lua-init=@<path>`` (extra_lua_init_args в runtime_config), т.е. ПОСЛЕ
``strategy-stats.lua``, и оборачивает глобальный ``circular_quality`` по тому же
pattern, что и strategy-stats.lua: свой wrapper сохраняет текущий глобальный
``circular_quality`` в локальную переменную и вызывает его после своей логики.

Содержимое генерируемого файла:
- ``ORCH_DOMAIN_GROUP`` — топ доменов из locked/history хранилища -> их dom-группа;
- ``ORCH_IP_RANGES`` — отсортированная таблица ``{start=, end=, group=}`` из тех же
  источников, что ``priors.group_for_ip`` (AS-диапазоны при равном start раньше ipset);
- ``ORCH_GROUP_PRIOR[askey][group] = strat`` — лучшая стратегия по приорам (priors.best_for);
- ``orch_group_of(hostkey, ip)`` — dom-группа по hostkey, иначе бинарный поиск по IP;
- обёртка ``circular_quality``: если hostkey новый (нет lock) и для его группы есть
  prior — ``hrec.nstrategy = prior`` (залоченные/preload не трогаем). Весь хук в pcall,
  любой эксепшн — pass-through к оригинальному circular_quality;
- ``ORCH_GAME_IP_RANGES`` — отсортированная merged-таблица игровых IPv4-диапазонов
  ``{start=, end=}`` (uint32) из ``lists/game-ipset.txt`` (наш lists dir), а если его
  нет — из shipped ipset-файлов с ``game`` в имени (install lists, read-only);
- обёртка глобала ``udp_global_hostkey`` (docs/hostkey-granularity.md §5): per-IP hostkey
  для UDP-игр — только для IP из ``ORCH_GAME_IP_RANGES`` и только когда оригинал вернул
  IP-ключ; возвращает plain IP без префикса ``"udp "``. Весь хук в guard
  ``type(udp_global_hostkey)=="function"``, при пустой таблице — ранний return.

Политика по процессам (``docs/process-attribution.md`` §2, ``core/pid_rules.py``):
``ORCH_PID_RULES`` + ``ORCH_PID_RULES_ENABLED`` и хук на каждый desync-вызов —
``desync.pid`` -> ``orch_proc_name(pid)`` (builtin патченного движка) -> принудительная
стратегия через уже существующий механизм локирования (синтетический hostkey
``orchpid_<имя>`` + ``slm_preload_locked``). Пустая таблица или отсутствие builtin →
хук не ставится, поведение движка не меняется.

Direct-first по периоду (``[direct_first]``, ``docs/probe-driven-learning.md`` §5):
``ORCH_DF_ENABLED``/``ORCH_DF_PERIOD_SEC``/``ORCH_DF_PROTO_TCP``/``ORCH_DF_PROTO_UDP``/
``ORCH_DF_GROUPS`` (эмиссия — ``core/direct_first.py``) и хук, который на каждый
desync-вызов смотрит: цель входит в одну из групп, протокол разрешён, период
истёк → ``hrec.nstrategy = 1`` (pass) и на ОДИН вызов маскируется лок
(обёртка ``slm_get_locked`` возвращает ``nil``, сам лок в SLM не снимается).
Пустой список групп = фича выключена, хук не ставится.

Файл ``data/lists/user/game-servers.ipset`` (пользовательский список игровых
серверов) читается вместе с игровыми диапазонами: его IP попадают в
``ORCH_GAME_IP_RANGES`` (per-IP hostkey UDP-игр) и считаются целями группы
``game`` для direct-first.

Групповой лок группы ``game`` (``[game_lock]``, docs/probe-driven-learning.md
§5, правило 1): ``ORCH_GL_*`` + ``ORCH_GAME_UNLOCKED`` (эмиссия —
:func:`render_game_lock_block`) и хук, подменяющий hostkey слепых целей группы
(IP из ``ORCH_GAME_IP_RANGES`` без SNI/домена) на синтетический ключ
``ORCH_GL_KEY`` — вся группа учится как одна цель (один hrec, одна SLM-запись,
один лок, один авто-unlock). Предохранитель: сервер, стабильно проваливающийся
под действующим групповым локом, точечно выводится из группы (дописывается в
``data/lists/user/game-servers-unlocked.ipset`` и учится самостоятельно).
Ставится ПОСЛЕ direct-first, ДО политики по процессам.
"""

from __future__ import annotations

import ipaddress
import os
import re
import shlex
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from orch.core import direct_first, pid_rules, priors
from orch.core.game_servers import GAME_SERVERS_FILE_NAME, game_servers_path
from orch.infra import config as _config
from orch.infra import storage
from orch.infra.layout import APPLICATION_PATHS, get_lists_dir, get_lists_user_dir
from orch.infra.storage import ORCHESTRA_ASKEYS

GROUP_PRIORS_LUA_NAME = "group_priors.lua"
# Имя файла игровых диапазонов в нашем writable lists dir (get_lists_dir).
GAME_IPSET_FILE_NAME = "game-ipset.txt"
# Сколько доменов максимум попадает в ORCH_DOMAIN_GROUP (топ из locked + history).
MAX_DOMAIN_GROUP_ENTRIES = 4000
# Синтетический hostkey группы "game" ([game_lock]): под ним все цели группы
# делят один набор стратегий и один лок (docs/probe-driven-learning.md §5, п.1).
# Без точек и букв — никогда не совпадёт ни с доменом, ни с IP-ключом движка.
GAME_LOCK_GROUP_KEY = "orchgame"
# Пользовательский список серверов, выведенных из группового лока предохранителем
# (data/lists/user): переживает рестарт движка — читается генерацией в
# ORCH_GAME_UNLOCKED, дописывается lua-хуком в момент точечного авто-unlock'а.
GAME_UNLOCK_FILE_NAME = "game-servers-unlocked.ipset"


def default_group_priors_lua_path() -> Path:
    """Путь генерируемого файла по умолчанию: ``<data root>/lua/group_priors.lua``."""
    return _config.data_dir() / "lua" / GROUP_PRIORS_LUA_NAME


def build_ip_ranges_table() -> list[dict[str, Any]]:
    """Отсортированная таблица диапазонов ``{start, end, group}`` из источников priors.

    Сортировка: по start, при равенстве AS-диапазоны (``asn:``) раньше ipset —
    это же правило приоритета использует ``priors.group_for_ip``.
    """
    ranges = priors.ip_ranges()
    table = [
        {"start": int(start), "end": int(end), "group": str(label)}
        for start, end, label in ranges
    ]
    table.sort(key=lambda row: (row["start"], 0 if row["group"].startswith("asn:") else 1, row["end"], row["group"]))
    return table


# Строка-диапазон "a.b.c.d - e.f.g.h" (как в ipset-файлах поставки).
_DASH_RANGE_RE = re.compile(r"^(\d{1,3}(?:\.\d{1,3}){3})\s*-\s*(\d{1,3}(?:\.\d{1,3}){3})$")


def _ipv4_to_int(ip: str) -> Optional[int]:
    """str IPv4 -> int или None (строгая валидация через ipaddress)."""
    try:
        return int(ipaddress.IPv4Address(str(ip).strip()))
    except ValueError:
        return None


def _parse_game_ipset_lines(text: str) -> list[tuple[int, int]]:
    """Строки ipset-файла -> ``[(start, end)]`` для IPv4 (uint32).

    Поддерживает CIDR, одиночный IP и диапазон ``a-b``; пустые строки и комментарии
    ``#``/``;`` пропускаются; IPv6-строки (с ``:``) — тоже (диапазоны только IPv4).
    Невалидные строки молча пропускаются (как парсер ipset-файлов GUI).
    """
    out: list[tuple[int, int]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if ":" in line:
            continue  # IPv6 — не поддерживаем (диапазоны uint32)
        if "/" in line:
            try:
                net = ipaddress.IPv4Network(line, strict=False)
            except ValueError:
                continue
            out.append((int(net.network_address), int(net.broadcast_address)))
            continue
        m = _DASH_RANGE_RE.match(line)
        if m:
            a = _ipv4_to_int(m.group(1))
            b = _ipv4_to_int(m.group(2))
            if a is not None and b is not None:
                out.append((min(a, b), max(a, b)))
            continue
        value = _ipv4_to_int(line)
        if value is not None:
            out.append((value, value))
    return out


def _merge_ip_ranges(ranges: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Сортирует диапазоны по start и склеивает пересекающиеся/соприкасающиеся.

    На выходе merged-таблица (диапазоны не пересекаются), для которой бинарный
    поиск в сгенерированном lua-коде корректен.
    """
    ordered = sorted((int(a), int(b)) for a, b in ranges if int(a) <= int(b))
    merged: list[list[int]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1] + 1:
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def game_ipset_source_files() -> list[Path]:
    """Файлы-источники игровых диапазонов (по приоритету).

    1. ``<get_lists_dir()>/game-ipset.txt`` — наш writable lists dir, если существует;
    2. иначе — все shipped файлы с ``game`` в имени из install lists (read-only).

    Пользовательский список ``data/lists/user/game-servers.ipset`` сюда НЕ входит:
    он дописывается отдельным источником в :func:`game_ranges_source_files`.
    """
    ours = Path(get_lists_dir()) / GAME_IPSET_FILE_NAME
    if ours.is_file():
        return [ours]
    install_lists = APPLICATION_PATHS.install_lists_dir
    if not install_lists.is_dir():
        return []
    return sorted(path for path in install_lists.glob("*.txt") if "game" in path.name.lower())


def game_ranges_source_files() -> list[Path]:
    """Все файлы игровых диапазонов: пользовательский список серверов + базовые.

    Порядок важен только для детерминизма (диапазоны всё равно мержатся):
    ``data/lists/user/game-servers.ipset`` идёт первым — это то, что видит и
    правит пользователь (в т.ч. то, что дописало автообнаружение), дальше —
    :func:`game_ipset_source_files`.
    """
    sources: list[Path] = []
    user_file = Path(game_servers_path())
    if user_file.is_file():
        sources.append(user_file)
    for path in game_ipset_source_files():
        if path not in sources:
            sources.append(path)
    return sources


def build_game_ip_ranges_table() -> list[dict[str, Any]]:
    """Отсортированная merged-таблица игровых диапазонов ``{start, end}`` для ``ORCH_GAME_IP_RANGES``.

    Источники — :func:`game_ranges_source_files`: пользовательский
    ``data/lists/user/game-servers.ipset`` (IP/CIDR построчно, ``#``-комментарии),
    наш ``lists/game-ipset.txt``, а если его нет — shipped ipset-файлы с ``game``
    в имени. Диапазоны IPv4 как uint32, пересечения смержены, сортировка по start.
    """
    raw: list[tuple[int, int]] = []
    for path in game_ranges_source_files():
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        raw.extend(_parse_game_ipset_lines(text))
    return [{"start": start, "end": end} for start, end in _merge_ip_ranges(raw)]


def game_unlock_file_path() -> Path:
    """Путь списка серверов, выведенных из группового лока предохранителем.

    Живёт рядом с пользовательским ``game-servers.ipset`` (``data/lists/user``):
    это состояние группового лока, а не источник диапазонов — в
    :func:`game_ranges_source_files` он НЕ входит.
    """
    return Path(get_lists_user_dir()) / GAME_UNLOCK_FILE_NAME


def read_game_unlocked_servers(path: str | Path | None = None) -> list[str]:
    """Отсортированный список IP, выведенных из группового лока ([game_lock]).

    Формат — одиночный IPv4 построчно (lua-хук дописывает файл дополнением);
    ``#``/``;``-комментарии и мусор молча пропускаются, дубликаты схлопываются.
    """
    target = Path(path) if path is not None else game_unlock_file_path()
    if not target.is_file():
        return []
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    found: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        value = _ipv4_to_int(line)
        if value is not None:
            found.add(str(ipaddress.IPv4Address(value)))
    return sorted(found)


def game_lock_enabled(cfg: Any = None) -> bool:
    """Включён ли групповой лок группы "game" (``[game_lock].enabled``).

    Отдельный ключ, НЕ связанный с ``[direct_first].groups``: direct-first —
    про прямые попытки, групповой лок — про обучение; связка через OR делала бы
    выключение одной фичи невозможным без другой (см.
    docs/probe-driven-learning.md §5). Дефолт AppConfig — выключен; config.toml
    поставки включает явно. Конфиг недоступен — выключен (движок как раньше).
    """
    try:
        config = cfg if cfg is not None else _config.get_config()
        return bool(getattr(config, "game_lock_enabled", False))
    except Exception:
        return False


def game_lock_unlock_fails(cfg: Any = None) -> int:
    """Порог предохранителя: FAIL подряд одного сервера под групповым локом."""
    try:
        config = cfg if cfg is not None else _config.get_config()
        value = int(getattr(config, "game_lock_unlock_fails", 3))
    except Exception:
        value = 3
    return max(1, min(value, 1000))


def render_game_lock_block(cfg: Any = None) -> str:
    """Фрагмент lua-init: константы ``ORCH_GL_*`` для хука группового лока.

    ``ORCH_GAME_UNLOCKED`` — серверы, выведенные предохранителем в прошлых
    запусках (читаются из user-списка): их lua-хук не подменяет, они учатся
    самостоятельно. Список отсортирован, текст детерминирован.
    """
    unlocked = read_game_unlocked_servers()
    rows = "".join(f"  [{_lua_quote(ip)}] = true,\n" for ip in unlocked)
    body = rows or "  -- empty\n"
    unlock_file = str(game_unlock_file_path()).replace("\\", "/")
    return (
        "-- [game_lock] (docs/probe-driven-learning.md §5, правило 1): групповой\n"
        "-- лок группы \"game\": все цели группы (IP из ORCH_GAME_IP_RANGES со\n"
        "-- слепым hostkey) учатся как ОДНА цель под ключом ORCH_GL_KEY — один\n"
        "-- набор стратегий, один лок, один авто-unlock. Предохранитель: сервер,\n"
        "-- стабильно проваливающийся под действующим локом (ORCH_GL_UNLOCK_FAILS\n"
        "-- FAIL подряд), точечно выводится из группы (ORCH_GL_UNLOCK_FILE).\n"
        f"ORCH_GL_ENABLED = {direct_first.lua_bool(game_lock_enabled(cfg))}\n"
        f"ORCH_GL_KEY = {_lua_quote(GAME_LOCK_GROUP_KEY)}\n"
        f"ORCH_GL_UNLOCK_FAILS = {game_lock_unlock_fails(cfg)}\n"
        f"ORCH_GL_UNLOCK_FILE = {_lua_quote(unlock_file)}\n"
        "ORCH_GAME_UNLOCKED = {\n"
        f"{body}"
        "}\n"
    )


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


def build_domain_group_table(max_entries: int = MAX_DOMAIN_GROUP_ENTRIES) -> dict[str, str]:
    """hostkey -> dom-группа для топа доменов из locked (все askey) + history хранилища."""
    table: dict[str, str] = {}
    for askey in ORCHESTRA_ASKEYS:
        for target in storage.get_orchestra_locked_map(askey):
            if target:
                table[target] = priors.group_for_host(target)
    history = storage.get_orchestra_history()
    if isinstance(history, dict):
        for target in history:
            if target and target not in table:
                table[target] = priors.group_for_host(target)
    if len(table) > max_entries:
        # при переполнении — лексикографически первые (детерминированно)
        table = dict(sorted(table.items())[:max_entries])
    return dict(sorted(table.items()))


def build_group_prior_table() -> dict[str, dict[str, int]]:
    """``{askey: {group: strat}}`` из priors.best_for по всем группам секции priors."""
    section = priors.get_priors_section()
    groups = section.get("groups")
    result: dict[str, dict[str, int]] = {}
    if not isinstance(groups, dict):
        return result
    for group in sorted(groups.keys()):
        for askey in ORCHESTRA_ASKEYS:
            best = priors.best_for(group, askey)
            if best is not None:
                result.setdefault(askey, {})[group] = int(best)
    return result


_LUA_TEMPLATE_HEAD = """\
-- Auto-generated by orch.core.lua_priors -- DO NOT EDIT.
-- Приоры групп целей: подключается через --lua-init ПОСЛЕ strategy-stats.lua
-- (extra_lua_init_args в orch.core.runtime_config) и оборачивает circular_quality.
-- Generated: {generated}

ORCH_DOMAIN_GROUP = {{
{domain_lines}}}

ORCH_IP_RANGES = {{
{ip_range_lines}}}

ORCH_GAME_IP_RANGES = {{
{game_range_lines}}}

ORCH_GROUP_PRIOR = {{
{group_prior_lines}}}

-- Per-process политика (docs/process-attribution.md §2 §3): ключ — basename exe в
-- нижнем регистре, значение — "auto" | "pass" | "strategy:<N>" (N — номер стратегии
-- runtime-конфига). Пустая таблица = политика по процессам не применяется.
{pid_rules_block}
{direct_first_block}
{game_lock_block}"""

_LUA_TEMPLATE_TAIL = """\

-- str IPv4 -> number (или nil)
local function orch_ip_to_number(ip)
    if type(ip) ~= "string" then return nil end
    local a, b, c, d = string.match(ip, "^(%d+)%.(%d+)%.(%d+)%.(%d+)$")
    if not a then return nil end
    a, b, c, d = tonumber(a), tonumber(b), tonumber(c), tonumber(d)
    if not a or not b or not c or not d then return nil end
    if a > 255 or b > 255 or c > 255 or d > 255 then return nil end
    return ((a * 256 + b) * 256 + c) * 256 + d
end

local function orch_is_ip_string(s)
    return type(s) == "string" and string.match(s, "^%d+%.%d+%.%d+%.%d+$") ~= nil
end

-- prefix max(end) для раннего выхода при бинарном поиске
local ORCH_IP_MAXEND = {}
do
    local m = 0
    for i, r in ipairs(ORCH_IP_RANGES) do
        if r["end"] > m then m = r["end"] end
        ORCH_IP_MAXEND[i] = m
    end
end

-- бинарный поиск: правый крайний диапазон с start <= v, содержащий v;
-- при наложении AS vs ipset предпочитается asn (он раньше при равном start)
local function orch_ip_group(ip)
    local v = orch_ip_to_number(ip)
    if not v then return nil end
    local n = #ORCH_IP_RANGES
    if n == 0 then return nil end
    local lo, hi = 1, n
    local idx = 0
    while lo <= hi do
        local mid = math.floor((lo + hi) / 2)
        if ORCH_IP_RANGES[mid].start <= v then
            idx = mid
            lo = mid + 1
        else
            hi = mid - 1
        end
    end
    local best = nil
    while idx >= 1 and ORCH_IP_MAXEND[idx] >= v do
        local r = ORCH_IP_RANGES[idx]
        if r.start <= v and v <= r["end"] then
            if best == nil or string.sub(r.group, 1, 4) == "asn:" then
                best = r.group
                if string.sub(best, 1, 4) == "asn:" then break end
            end
        end
        idx = idx - 1
    end
    return best
end

-- бинарный поиск в merged-таблице диапазонов {start=, [\"end\"]=} (uint32).
-- Общий для ORCH_GAME_IP_RANGES: используется hostkey-хуком UDP-игр и direct-first.
local function orch_ip_in_merged(ranges, ip)
    local v = orch_ip_to_number(ip)
    if not v or type(ranges) ~= \"table\" then return false end
    local lo, hi, idx = 1, #ranges, 0
    while lo <= hi do
        local mid = math.floor((lo + hi) / 2)
        if ranges[mid].start <= v then
            idx = mid
            lo = mid + 1
        else
            hi = mid - 1
        end
    end
    while idx >= 1 do
        local r = ranges[idx]
        if r[\"end\"] < v then break end
        if r.start <= v and v <= r[\"end\"] then return true end
        idx = idx - 1
    end
    return false
end

-- dom-группа по hostkey (известный домен или NLD-cut), иначе бинарный поиск по IP
function orch_group_of(hostkey, ip)
    if hostkey and ORCH_DOMAIN_GROUP[hostkey] then
        return ORCH_DOMAIN_GROUP[hostkey]
    end
    if hostkey and not orch_is_ip_string(hostkey) then
        local labels = {}
        for part in string.gmatch(hostkey, "[^%.]+") do
            labels[#labels + 1] = part
        end
        if #labels > 2 then
            return "dom:" .. labels[#labels - 1] .. "." .. labels[#labels]
        end
        return "dom:" .. hostkey
    end
    if ip then
        return orch_ip_group(ip)
    end
    if hostkey then
        return orch_ip_group(hostkey)
    end
    return nil
end

local orch_prior_circular_quality = nil

local function orch_apply_group_prior(desync)
    if not desync or not desync.arg then return end
    local askey = (desync.arg.key and #desync.arg.key > 0) and desync.arg.key or desync.func_instance
    if ORCH_LEARNING_ORDER and ORCH_LEARNING_ORDER[askey] then return end
    local per_askey = askey and ORCH_GROUP_PRIOR[askey]
    if not per_askey then return end
    if not (standard_hostkey and automate_host_record) then return end
    local hostkey = standard_hostkey(desync)
    if not hostkey then return end
    -- залоченные не трогаем
    if slm_get_locked and slm_get_locked(askey, hostkey) then return end
    local ip = nil
    if host_ip then
        local ok_ip, ip_val = pcall(host_ip, desync)
        if ok_ip then ip = ip_val end
    end
    local group = orch_group_of(hostkey, ip)
    if not group then return end
    local prior = per_askey[group]
    if not prior then return end
    local hrec = automate_host_record(desync)
    if not hrec then return end
    -- только для "новых" хостов: nstrategy ещё не выставлена
    if not hrec.nstrategy then
        hrec.nstrategy = prior
        if DLOG then
            DLOG("group_priors: hostkey=" .. tostring(hostkey) .. " group=" .. tostring(group) ..
                " prior=" .. tostring(prior) .. " [" .. tostring(askey) .. "]")
        end
    end
end

function install_orch_group_prior_wrapper()
    if circular_quality and not orch_prior_circular_quality then
        orch_prior_circular_quality = circular_quality
        circular_quality = function(ctx, desync)
            -- весь хук в pcall: любой эксепшн — pass-through
            local ok, err = pcall(orch_apply_group_prior, desync)
            if not ok and DLOG_ERR then
                DLOG_ERR("group_priors: " .. tostring(err))
            end
            return orch_prior_circular_quality(ctx, desync)
        end
        if DLOG then
            DLOG("group_priors: circular_quality wrapper installed")
        end
    end
end

install_orch_group_prior_wrapper()
"""

# hostkey-хук per-IP для UDP-игр по docs/hostkey-granularity.md §5. Конкатенируется
# после _LUA_TEMPLATE_TAIL, поэтому local orch_ip_to_number из tail уже в scope.
# ORCH_GAME_IP_RANGES — merged и отсортирована по start (делает build_game_ip_ranges_table),
# поэтому бинарный поиск ниже корректен.
_LUA_TEMPLATE_HOSTKEY = """\

-- ── hostkey-хук per-IP для UDP-игр (docs/hostkey-granularity.md §5) ──────────
-- ORCH_GAME_IP_RANGES объявлена выше: {start=, end=} uint32, отсортирована по start,
-- пересечения смержены. Весь хук в guard: если движок не определил udp_global_hostkey —
-- ничего не трогаем.
if type(udp_global_hostkey) == "function" then
    local orch_orig_udp_global_hostkey = udp_global_hostkey  -- определён в combined-detector.lua:729

    -- бинарный поиск: правый крайний диапазон с start <= v, содержащий v
    -- (orch_ip_to_number определён выше в этом же файле)
    local function orch_ip_in_game_ranges(ip)
        local v = orch_ip_to_number(ip)
        if not v then return false end
        local lo, hi, idx = 1, #ORCH_GAME_IP_RANGES, 0
        while lo <= hi do
            local mid = math.floor((lo + hi) / 2)
            if ORCH_GAME_IP_RANGES[mid].start <= v then
                idx = mid
                lo = mid + 1
            else
                hi = mid - 1
            end
        end
        while idx >= 1 do
            local r = ORCH_GAME_IP_RANGES[idx]
            if r["end"] < v then break end
            if r.start <= v and v <= r["end"] then return true end
            idx = idx - 1
        end
        return false
    end

    -- переопределяем ГЛОБАЛ: circular_quality зовёт его по имени через
    -- _G[desync.arg.hostkey](desync) в момент вызова (combined-detector.lua:1001,
    -- zapret-auto.lua:36) — подхватывается всеми вызовами
    function udp_global_hostkey(desync)
        local ok, res = pcall(orch_orig_udp_global_hostkey, desync)
        if not ok then
            if DLOG_ERR then DLOG_ERR("orch_hostkey: orig failed: " .. tostring(res)) end
            return nil  -- как is_local_ip: nil = skip processing
        end
        if res == nil then return nil end  -- nil-семантика оригинала сохраняется
        if #ORCH_GAME_IP_RANGES == 0 then return res end  -- пустая таблица = no-op
        local ip = nil
        if host_ip then
            local ok2, ip2 = pcall(host_ip, desync)
            if ok2 then ip = ip2 end
        end
        if ip and orch_ip_in_game_ranges(ip) then
            -- per-IP ТОЛЬКО когда оригинал вернул IP-ключ (/16 "udp x.y.0.0" или полный IP);
            -- домены/service-ключи (quic, stun, ...) проходят без изменений
            local is_ip_key = (res == ip) or (res == "udp " .. ip) or
                (type(res) == "string" and res:match("^udp %d+%.%d+%.0%.0$") ~= nil)
            if is_ip_key then
                -- plain full IP без "udp ": нет букв -> suffix-walk в circular_quality не сработает
                if DLOG then
                    DLOG("orch_hostkey: per-IP " .. tostring(ip) .. " (was " .. tostring(res) .. ")")
                end
                return ip
            end
        end
        return res
    end

    if DLOG then
        DLOG("group_priors: udp_global_hostkey per-IP wrapper installed, ranges=" .. #ORCH_GAME_IP_RANGES)
    end
end
"""

# Хук direct-first по периоду ([direct_first], docs/probe-driven-learning.md §5,
# правило 2). Ставится ПОСЛЕ приоров и hostkey-хука (ему нужны ORCH_DF_* и
# orch_ip_in_merged), но ДО хука политики по процессам: тот остаётся внешним.
_LUA_TEMPLATE_DIRECT_FIRST = """\

-- ── direct-first по периоду ([direct_first]) ─────────────────────────────────
-- docs/probe-driven-learning.md §5, правило 2; константы ORCH_DF_* — выше
-- (эмиссия: core/direct_first.py). Первая попытка за период для целей из групп
-- ORCH_DF_GROUPS идёт прямым проходом (стратегия 1 = поставочный pass),
-- независимо от закреплённой стратегии:
--   * если лок есть, он маскируется на ОДИН вызов circular_quality (обёртка
--     slm_get_locked возвращает nil; в SLM лок НЕ снимается), поэтому следующий
--     вызов снова пойдёт закреплённой стратегией;
--   * hrec.nstrategy = 1 — стратегия текущего вызова;
--   * не пустило — штатная логика движка сама запишет FAIL по стратегии 1 и
--     повернёт на следующую; закреплённая в SLM не потеряна.
-- Не трогаем: цели с мёртвым pass (slm_should_skip_pass), заблокированную
-- стратегию 1 (slm_is_blocked), user-локи (защищены от авто-unlock), политику по
-- процессам (её хук стоит выше и подменяет hostkey на синтетический orchpid_*,
-- которого нет в группах).
-- ORCH_DF_ENABLED = false (groups = []) — хук не ставится, поведение прежнее.
local ORCH_DF_LAST = {}    -- ["askey|hostkey"] = os.time() последней direct-попытки
local ORCH_DF_LAST_N = 0
local ORCH_DF_MEMBER = {}  -- [hostkey] = true/false — членство в группах (кэш)
local ORCH_DF_MEMBER_N = 0
local ORCH_DF_ARMED = {}   -- [askey] = hostkey, чей лок маскируется в этом вызове
local ORCH_DF_CACHE_MAX = 4096

local function orch_df_askey(desync)
    local key = desync and desync.arg and desync.arg.key
    if type(key) == "string" and #key > 0 then return key end
    return "default"
end

-- протокол вызова в списке ORCH_DF_PROTO_*: у desync-вызова доступны только dis.tcp/dis.udp
local function orch_df_proto_ok(desync)
    local dis = desync and desync.dis
    if not dis then return false end
    if dis.tcp then return ORCH_DF_PROTO_TCP == true end
    if dis.udp then return ORCH_DF_PROTO_UDP == true end
    return false
end

-- IP в игровых диапазонах (ORCH_GAME_IP_RANGES = game-servers.ipset + game-ipset):
-- тот же merged-набор, что у hostkey-хука UDP-игр, поэтому ищем общим helper'ом
local function orch_df_game_ip(ip)
    if type(ORCH_GAME_IP_RANGES) ~= "table" or #ORCH_GAME_IP_RANGES == 0 then return false end
    return orch_ip_in_merged(ORCH_GAME_IP_RANGES, ip)
end

-- цель входит в подключённую группу: priors-группа (dom:/asn:/ipset:) или "game"
-- (IP из пользовательского списка игровых серверов). Результат кэшируется по hostkey.
local function orch_df_member(hostkey, ip)
    if hostkey and ORCH_DF_MEMBER[hostkey] ~= nil then return ORCH_DF_MEMBER[hostkey] end
    local member = false
    if type(orch_group_of) == "function" then
        local ok, group = pcall(orch_group_of, hostkey, ip)
        if ok and group and ORCH_DF_GROUPS[group] then member = true end
    end
    if not member and ip and ORCH_DF_GROUPS["game"] and orch_df_game_ip(ip) then
        member = true
    end
    if hostkey then
        if ORCH_DF_MEMBER_N >= ORCH_DF_CACHE_MAX then
            ORCH_DF_MEMBER = {}
            ORCH_DF_MEMBER_N = 0
        end
        ORCH_DF_MEMBER[hostkey] = member
        ORCH_DF_MEMBER_N = ORCH_DF_MEMBER_N + 1
    end
    return member
end

-- hostkey в том виде, в каком его увидит circular_quality: та же функция, что в arg
local function orch_df_hostkey(desync)
    local name = desync and desync.arg and desync.arg.hostkey
    local fn = nil
    if type(name) == "string" and #name > 0 then
        if type(_G[name]) ~= "function" then return nil end
        fn = _G[name]
    elseif type(standard_hostkey) == "function" then
        fn = standard_hostkey
    end
    if not fn then return nil end
    local ok, res = pcall(fn, desync)
    if not ok then return nil end
    return res
end

-- не больше одной direct-попытки на пару askey+hostkey за ORCH_DF_PERIOD_SEC.
-- Под групповым локом ([game_lock]) hostkey здесь — групповой ключ, а период
-- direct-попыток обязан оставаться per-server: берём реальный ключ цели
-- (orch_gl_real_key даёт IP/ключ подмены, nil вне групповых вызовов).
local function orch_df_due(desync, hostkey)
    local due_host = hostkey
    if type(orch_gl_real_key) == "function" then
        local ok_gl, real_key = pcall(orch_gl_real_key)
        if ok_gl and type(real_key) == "string" and #real_key > 0 then
            due_host = real_key
        end
    end
    local key = orch_df_askey(desync) .. "|" .. due_host
    local now = os.time()
    local last = ORCH_DF_LAST[key]
    if last and (now - last) < ORCH_DF_PERIOD_SEC then return false end
    if ORCH_DF_LAST_N >= ORCH_DF_CACHE_MAX then
        ORCH_DF_LAST = {}
        ORCH_DF_LAST_N = 0
    end
    ORCH_DF_LAST[key] = now
    ORCH_DF_LAST_N = ORCH_DF_LAST_N + 1
    return true
end

-- вызывается ПЕРЕД circular_quality: true = этот вызов идёт прямым проходом
function orch_df_prepare(desync)
    if not ORCH_DF_ENABLED then return false end
    if not desync or not desync.arg then return false end
    if not orch_df_proto_ok(desync) then return false end
    if type(automate_host_record) ~= "function" then return false end
    local hostkey = orch_df_hostkey(desync)
    if not hostkey or hostkey == "" then return false end
    if type(slm_normalize_hostkey) == "function" then
        local ok_norm, normalized = pcall(slm_normalize_hostkey, hostkey)
        if ok_norm and normalized then hostkey = normalized end
    end
    local ip = nil
    if type(host_ip) == "function" then
        local ok_ip, ip_val = pcall(host_ip, desync)
        if ok_ip then ip = ip_val end
    end
    if not orch_df_member(hostkey, ip) then return false end
    local askey = orch_df_askey(desync)
    -- pass по цели известен как мёртвый: попытку не тратим (как PASS-RETRY v1)
    if type(slm_should_skip_pass) == "function" and slm_should_skip_pass(hostkey) then return false end
    if type(slm_is_blocked) == "function" and slm_is_blocked(askey, hostkey, 1) then return false end
    local hrec = automate_host_record(desync)
    if not hrec then return false end
    if not orch_df_due(desync, hostkey) then return false end
    hrec.nstrategy = 1
    ORCH_DF_ARMED[askey] = hostkey
    if DLOG then
        DLOG("direct_first: " .. tostring(hostkey) .. " -> pass (период " ..
            tostring(ORCH_DF_PERIOD_SEC) .. " c) [" .. tostring(askey) .. "]")
    end
    return true
end

function orch_df_disarm(desync)
    if desync then ORCH_DF_ARMED[orch_df_askey(desync)] = nil end
end

-- попадает ли запрос лока под маску текущего вызова: сам hostkey или его суффикс
-- (SUFFIX-LOCK в circular_quality обходит FQDN по частям — они тоже direct)
local function orch_df_match_armed(askey, hostkey)
    local armed = ORCH_DF_ARMED[askey or "default"]
    if not armed or hostkey == nil then return false end
    if hostkey == armed then return true end
    local n = #hostkey
    if n > 0 and #armed > n and string.sub(armed, #armed - n) == "." .. hostkey then
        return true
    end
    return false
end

local orch_df_prev_get_locked = nil

-- маска лока: на время вызова armed-цели slm_get_locked отвечает nil
function install_orch_get_locked_mask()
    if type(slm_get_locked) ~= "function" or orch_df_prev_get_locked then return end
    orch_df_prev_get_locked = slm_get_locked
    slm_get_locked = function(askey, hostkey)
        if orch_df_match_armed(askey, hostkey) then
            if DLOG then
                DLOG("direct_first: лок " .. tostring(hostkey) .. " скрыт на вызов -> pass")
            end
            return nil
        end
        return orch_df_prev_get_locked(askey, hostkey)
    end
end

local orch_df_prev_circular_quality = nil

function install_orch_direct_first_wrapper()
    if not ORCH_DF_ENABLED then return end
    if type(circular_quality) ~= "function" or orch_df_prev_circular_quality then return end
    install_orch_get_locked_mask()
    orch_df_prev_circular_quality = circular_quality
    circular_quality = function(ctx, desync)
        local ok, armed = pcall(orch_df_prepare, desync)
        if not ok then
            if DLOG_ERR then DLOG_ERR("direct_first: " .. tostring(armed)) end
            armed = false
        end
        local ok_call, verdict = pcall(orch_df_prev_circular_quality, ctx, desync)
        if armed then pcall(orch_df_disarm, desync) end
        if not ok_call then error(verdict) end
        return verdict
    end
    if DLOG then
        DLOG("direct_first: wrapper circular_quality установлен (pass первой попыткой периода)")
    end
end

install_orch_direct_first_wrapper()
"""

# Хук группового лока группы "game" ([game_lock], docs/probe-driven-learning.md
# §5, правило 1). Ставится ПОСЛЕ direct-first: обёртка direct-first работает в
# пространстве группового ключа (лок группы маскируется её же mask-механизмом),
# а период direct-попыток остаётся per-server (orch_df_due берёт реальный ключ
# через orch_gl_real_key). Политика по процессам ставится позже — её обёртка
# внешняя и сильнее: orchpid_* (буквы) группой не становятся.
_LUA_TEMPLATE_GAME_LOCK = """\

-- ── групповой лок группы "game" ([game_lock]) ────────────────────────────────
-- docs/probe-driven-learning.md §5, правило 1: все цели группы game (IP из
-- ORCH_GAME_IP_RANGES со «слепым» hostkey — без SNI/домена) учатся как ОДНА
-- цель под ключом ORCH_GL_KEY: один hrec (ротация/счётчик фейлов), одна
-- SLM-запись, один лок, один авто-unlock. Механика подмены — та же, что у
-- политики по процессам (desync.arg.hostkey -> orch_gl_hostkey), а
-- LOCK/AUTO-UNLOCK движка по групповому ключу сервис кладёт в settings.sqlite3
-- и предзагружает learned-strategies.lua как для обычного хоста. Новые серверы
-- (IP в диапазонах, включая автообнаруженные) сразу попадают под групповой лок.
-- Предохранитель: сервер, стабильно проваливающийся ПОД действующим групповым
-- локом (ORCH_GL_UNLOCK_FAILS FAIL подряд; SUCCESS сбрасывает; direct-попытки
-- direct-first не считаются — их лок маскирован), точечно выводится из группы:
-- дописывается в ORCH_GL_UNLOCK_FILE и дальше учится самостоятельно, как раньше.
-- ORCH_GL_ENABLED = false — блок не выполняется, поведение движка прежнее.
if ORCH_GL_ENABLED and type(circular_quality) == "function" then
    local orch_gl_prev_circular = nil
    local orch_gl_prev_record = nil
    local orch_gl_saved_arg = nil
    local orch_gl_saved_hostkey = nil
    local orch_gl_active_ip = nil      -- реальный IP сервера текущего вызова
    local orch_gl_active_key = nil     -- hostkey вызова до подмены
    local orch_gl_fails = {}           -- [ip] = подряд идущие FAIL под локом
    local orch_gl_excluded = {}       -- [ip] = true — сервер вне группы

    -- предзагруженные исключения (game-servers-unlocked.ipset прошлых запусков)
    for orch_gl_ip in pairs(ORCH_GAME_UNLOCKED) do
        orch_gl_excluded[orch_gl_ip] = true
    end

    -- реальный ключ цели: нужен direct-first для per-server периода
    function orch_gl_real_key()
        if orch_gl_active_ip ~= nil then return orch_gl_active_ip end
        return orch_gl_active_key
    end

    -- hostkey подмены: один ключ на всю группу
    function orch_gl_hostkey(desync)
        return ORCH_GL_KEY
    end

    -- hostkey вызова без подмены (та же функция, которую выберет circular_quality)
    local function orch_gl_natural_hostkey(desync)
        local name = desync and desync.arg and desync.arg.hostkey
        local fn = nil
        if type(name) == "string" and #name > 0 then
            if type(_G[name]) ~= "function" then return nil end
            fn = _G[name]
        elseif type(standard_hostkey) == "function" then
            fn = standard_hostkey
        end
        if not fn then return nil end
        local ok, res = pcall(fn, desync)
        if not ok then return nil end
        return res
    end

    -- «слепой» ключ: per-IP (без букв) или слепой /16-ключ "udp x.y.0.0".
    -- Домены, сервис-ключи (quic/stun/...) и синтетика orchpid_* имеют буквы —
    -- группой не становятся, их обучение движок не меняет.
    local function orch_gl_key_is_blind(hostkey)
        if type(hostkey) ~= "string" or #hostkey == 0 then return false end
        if hostkey:match("[a-zA-Z]") == nil then return true end
        if hostkey:match("^udp +[%d%.]+$") then return true end
        return false
    end

    -- предохранитель: счёт по серверу, только под действующим групповым локом
    local function orch_gl_note_result(askey, key, strategy, success)
        if orch_gl_active_ip == nil then return end
        if key ~= ORCH_GL_KEY then return end
        if success then
            orch_gl_fails[orch_gl_active_ip] = nil
            return
        end
        if type(slm_get_locked) ~= "function" then return end
        -- nil = лока нет (или его маскирует direct-first на direct-попытке):
        -- фейл вне действующего группового лока в счёт не идёт
        local ok, locked = pcall(slm_get_locked, askey, key)
        if not ok or locked == nil then return end
        local ip = orch_gl_active_ip
        local n = (orch_gl_fails[ip] or 0) + 1
        if n < ORCH_GL_UNLOCK_FAILS then
            orch_gl_fails[ip] = n
            if DLOG then
                DLOG("game_lock: " .. ip .. " FAIL " .. n .. "/" ..
                    ORCH_GL_UNLOCK_FAILS .. " под групповым локом [" .. tostring(askey) .. "]")
            end
            return
        end
        -- порог: точечный авто-unlock сервера — дальше учится самостоятельно
        orch_gl_fails[ip] = nil
        orch_gl_excluded[ip] = true
        if type(io) == "table" and type(io.open) == "function" and ORCH_GL_UNLOCK_FILE then
            local okf, handle = pcall(io.open, ORCH_GL_UNLOCK_FILE, "a")
            if okf and handle then
                pcall(function() handle:write(ip .. "\\n") end)
                pcall(function() handle:close() end)
            elseif DLOG_ERR then
                DLOG_ERR("game_lock: не удалось дописать " .. tostring(ip) ..
                    " в " .. tostring(ORCH_GL_UNLOCK_FILE))
            end
        end
        -- строка в формате события движка: парсер -> AUTO_UNLOCK этого IP ->
        -- сервис снимет его per-IP локи и покажет unlock в логе/UI
        DLOG("circular_quality: AUTO-UNLOCK [" .. tostring(askey) .. "] " .. ip ..
            " after " .. n .. " consecutive fails (game group lock)")
        DLOG("orch_game: сервер " .. ip .. " выведен из группового лока (" ..
            n .. " FAIL подряд), учится самостоятельно")
    end

    -- вызывается ПЕРЕД circular_quality: true = подмена установлена
    -- (после вызова обязателен orch_gl_restore)
    function orch_gl_prepare(desync)
        if not desync or not desync.arg then return false end
        if type(ORCH_GAME_IP_RANGES) ~= "table" or #ORCH_GAME_IP_RANGES == 0 then return false end
        local hostkey = orch_gl_natural_hostkey(desync)
        if not orch_gl_key_is_blind(hostkey) then return false end
        local ip = nil
        if type(host_ip) == "function" then
            local ok, value = pcall(host_ip, desync)
            if ok then ip = value end
        end
        if type(ip) ~= "string" then return false end
        if not orch_ip_in_merged(ORCH_GAME_IP_RANGES, ip) then return false end
        if orch_gl_excluded[ip] then return false end
        orch_gl_saved_arg = desync.arg
        orch_gl_saved_hostkey = desync.arg.hostkey
        orch_gl_active_ip = ip
        orch_gl_active_key = hostkey
        desync.arg.hostkey = "orch_gl_hostkey"
        if DLOG then
            DLOG("game_lock: " .. tostring(hostkey) .. " (" .. ip ..
                ") -> групповой ключ " .. ORCH_GL_KEY)
        end
        return true
    end

    -- снимает подмену после circular_quality (вернуть прежнее значение arg)
    function orch_gl_restore()
        local arg = orch_gl_saved_arg
        local saved = orch_gl_saved_hostkey
        orch_gl_saved_arg = nil
        orch_gl_saved_hostkey = nil
        orch_gl_active_ip = nil
        orch_gl_active_key = nil
        if arg ~= nil then
            local ok, err = pcall(function() arg.hostkey = saved end)
            if not ok and DLOG_ERR then
                DLOG_ERR("game_lock: не удалось восстановить hostkey: " .. tostring(err))
            end
        end
    end

    function install_orch_gl_wrapper()
        if orch_gl_prev_circular then return end
        orch_gl_prev_circular = circular_quality
        if type(slm_record_result) == "function" then
            orch_gl_prev_record = slm_record_result
            slm_record_result = function(askey, key, strategy, success)
                local ok, err = pcall(orch_gl_note_result, askey, key, strategy, success)
                if not ok and DLOG_ERR then
                    DLOG_ERR("game_lock: предохранитель: " .. tostring(err))
                end
                return orch_gl_prev_record(askey, key, strategy, success)
            end
        end
        circular_quality = function(ctx, desync)
            local applied = false
            local ok, res = pcall(orch_gl_prepare, desync)
            if ok then
                applied = res and true or false
            elseif DLOG_ERR then
                DLOG_ERR("game_lock: " .. tostring(res))
            end
            if not applied then
                -- не член группы / исключён / политика процесса: штатный путь
                return orch_gl_prev_circular(ctx, desync)
            end
            local ok_call, verdict = pcall(orch_gl_prev_circular, ctx, desync)
            pcall(orch_gl_restore)
            if not ok_call then error(verdict) end
            return verdict
        end
        if DLOG then
            DLOG("game_lock: wrapper установлен (группа game -> " .. ORCH_GL_KEY ..
                ", предохранитель " .. ORCH_GL_UNLOCK_FAILS .. " FAIL подряд)")
        end
    end

    install_orch_gl_wrapper()
end
"""

# Хук политики по процессам (docs/process-attribution.md §2). Ставится ПОСЛЕДНИМ,
# поэтому его обёртка circular_quality — внешняя: подмена hostkey действует на весь
# вызов (включая вложенные хуки), затем восстанавливается.
_LUA_TEMPLATE_PID = """\

-- ── политика по процессам (docs/process-attribution.md §2) ──────────────────
-- ORCH_PID_RULES/ORCH_PID_RULES_ENABLED объявлены выше. На каждом desync-вызове:
--   pid пакета (desync.pid, даёт патченный движок; 0/nil = неизвестен)
--   -> имя процесса (builtin orch_proc_name, свой ограниченный кэш pid -> name)
--   -> политика: "pass" (поставочная pass-стратегия, пакет не трогаем) /
--      "strategy:N" (принудительная стратегия N) / "auto" (хук молчит).
-- Принудительный выбор переиспользует ТОТ ЖЕ механизм, что пользовательские локи и
-- direct_ok: hostkey вызова подменяется на синтетический "orchpid_<имя>" и для него
-- ставится user-lock slm_preload_locked(askey, key, N, true). circular_quality
-- находит лок и выставляет hrec.nstrategy = N, поэтому лок реального хоста политику
-- процесса не перебивает (разные ключи в SLM_QUALITY).
-- В хуке только таблицы и builtin'ы движка: без файловых/сетевых операций.
-- Любая ошибка, отсутствие builtin или pid == 0 — pass-through (как "auto").
local ORCH_PID_NAME_CACHE_MAX = 1000
local orch_pid_name_cache = {}
local orch_pid_name_cache_n = 0
local orch_pid_name_fn = nil        -- builtin orch_proc_name; false = его нет
local orch_pid_name_checked = false
local orch_pid_locks = {}           -- [askey][key] = strategy — уже стоящий лок
local orch_pid_active_name = nil    -- имя процесса, действующее в текущем вызове
local orch_pid_saved_arg = nil      -- desync.arg до подмены hostkey
local orch_pid_saved_hostkey = nil

-- синтетический hostkey процесса: точки -> "_", иначе suffix-lock в
-- circular_quality пошёл бы искать лок по части имени ("exe")
local function orch_pid_key(name)
    return "orchpid_" .. string.gsub(name, "%.", "_")
end

-- builtin имени процесса: в поставочном движке его нет -> nil (поведение "auto")
local function orch_pid_builtin()
    if not orch_pid_name_checked then
        orch_pid_name_checked = true
        if type(orch_proc_name) == "function" then
            orch_pid_name_fn = orch_proc_name
        else
            orch_pid_name_fn = false
            if DLOG then
                DLOG("pid_rules: builtin orch_proc_name отсутствует (поставочный движок) — политика по процессам не применяется")
            end
        end
    end
    if orch_pid_name_fn == false then return nil end
    return orch_pid_name_fn
end

-- имя процесса по pid: nil, если недоступно. Кэш ограничен ORCH_PID_NAME_CACHE_MAX;
-- кэшируются только найденные имена (отрицательные ответы не кэшируем: pid
-- переиспользуется, а у движка свой LRU-кэш с инвалидацией по FLOW_DELETE/TTL).
local function orch_pid_name(pid)
    local cached = orch_pid_name_cache[pid]
    if cached then return cached end
    local fn = orch_pid_builtin()
    if not fn then return nil end
    local ok, res = pcall(fn, pid)
    if not ok or type(res) ~= "string" or res == "" then return nil end
    res = string.lower(res)
    if orch_pid_name_cache_n >= ORCH_PID_NAME_CACHE_MAX then
        orch_pid_name_cache = {}
        orch_pid_name_cache_n = 0
    end
    orch_pid_name_cache[pid] = res
    orch_pid_name_cache_n = orch_pid_name_cache_n + 1
    return res
end

-- pid текущего пакета: desync.pid (контракт §1), с запасным desync.arg.pid
local function orch_pid_of(desync)
    if not desync then return nil end
    local pid = desync.pid
    if type(pid) ~= "number" then
        local arg = desync.arg
        pid = arg and arg.pid
    end
    if type(pid) ~= "number" or pid <= 0 then return nil end
    return math.floor(pid)
end

-- политика -> номер стратегии ("pass" => 1); nil, если применять нечего
local function orch_pid_strategy(policy)
    if type(policy) ~= "string" or policy == "" or policy == "auto" then return nil end
    if policy == "pass" then return 1 end
    local number = string.match(policy, "^strategy:%s*(%d+)$")
    if not number then return nil end
    number = tonumber(number)
    if not number or number < 1 then return nil end
    return math.floor(number)
end

-- askey как в circular_quality: arg.key или "default" (у slm_get_locked тот же дефолт)
local function orch_pid_askey(desync)
    local key = desync and desync.arg and desync.arg.key
    if type(key) == "string" and #key > 0 then return key end
    return "default"
end

-- ставит (один раз на пару askey+процесс) user-lock на синтетический ключ
local function orch_pid_lock(askey, key, strategy)
    if type(slm_preload_locked) ~= "function" then return false end
    local locks = orch_pid_locks[askey]
    if not locks then
        locks = {}
        orch_pid_locks[askey] = locks
    end
    local cached = locks[key]
    if cached == strategy then return true end
    -- неудача кэшируется (blocked/нет стратегии): без спама в лог на каждый пакет,
    -- смена политики всё равно приходит с рестартом движка
    if cached == false then return false end
    local ok, res = pcall(slm_preload_locked, askey, key, strategy, true)
    if not ok or res == false then
        locks[key] = false
        if DLOG_ERR then
            DLOG_ERR("pid_rules: не удалось залочить " .. tostring(key) .. " -> " .. tostring(strategy))
        end
        return false
    end
    locks[key] = strategy
    if DLOG then
        DLOG("pid_rules: " .. tostring(key) .. " [" .. tostring(askey) .. "] -> принудительная стратегия " .. tostring(strategy))
    end
    return true
end

-- вызывается ПЕРЕД circular_quality: true = политика применена, hostkey подменён
-- (после вызова обязателен orch_pid_restore)
function orch_pid_prepare(desync)
    if not desync or not desync.arg then return false end
    local pid = orch_pid_of(desync)
    if not pid then return false end
    local name = orch_pid_name(pid)
    if not name then return false end
    local strategy = orch_pid_strategy(ORCH_PID_RULES[name])
    if not strategy then return false end
    local askey = orch_pid_askey(desync)
    local key = orch_pid_key(name)
    if not orch_pid_lock(askey, key, strategy) then return false end
    orch_pid_saved_arg = desync.arg
    orch_pid_saved_hostkey = desync.arg.hostkey
    orch_pid_active_name = name
    desync.arg.hostkey = "orch_pid_hostkey"
    return true
end

-- hostkey процесса: движок зовёт его по имени из desync.arg.hostkey
function orch_pid_hostkey(desync)
    local name = orch_pid_active_name
    if name then return orch_pid_key(name) end
    -- подмены нет (лок не встал) — ведём себя как поставочный hostkey
    if type(standard_hostkey) == "function" then
        local ok, res = pcall(standard_hostkey, desync)
        if ok then return res end
    end
    return nil
end

-- снимает подмену hostkey после circular_quality (вернуть прежнее значение arg)
function orch_pid_restore()
    orch_pid_active_name = nil
    local arg = orch_pid_saved_arg
    local saved = orch_pid_saved_hostkey
    orch_pid_saved_arg = nil
    orch_pid_saved_hostkey = nil
    if arg ~= nil then
        local ok, err = pcall(function() arg.hostkey = saved end)
        if not ok and DLOG_ERR then
            DLOG_ERR("pid_rules: не удалось восстановить hostkey: " .. tostring(err))
        end
    end
end

local orch_pid_prev_circular_quality = nil

-- есть ли хоть одна действующая политика ("pass"/"strategy:N")? Записи "auto" не
-- считаются: это поведение как без правила, ради них хук не нужен.
local function orch_pid_has_policy()
    for _name, policy in pairs(ORCH_PID_RULES) do
        if policy == "pass" then return true end
        if type(policy) == "string" and string.match(policy, "^strategy:%s*%d+$") then return true end
    end
    return false
end

function install_orch_pid_wrapper()
    -- выключено/нет действующих правил: хук не ставим, поведение движка не меняется
    if not ORCH_PID_RULES_ENABLED or not orch_pid_has_policy() then return end
    if type(circular_quality) ~= "function" or orch_pid_prev_circular_quality then return end
    orch_pid_prev_circular_quality = circular_quality
    circular_quality = function(ctx, desync)
        local applied = false
        local ok, res = pcall(orch_pid_prepare, desync)
        if ok then
            applied = res and true or false
        elseif DLOG_ERR then
            DLOG_ERR("pid_rules: " .. tostring(res))
        end
        if not applied then
            -- ошибка/нет pid/политика "auto": штатный путь без изменений
            return orch_pid_prev_circular_quality(ctx, desync)
        end
        local ok_call, verdict = pcall(orch_pid_prev_circular_quality, ctx, desync)
        pcall(orch_pid_restore)
        if not ok_call then error(verdict) end
        return verdict
    end
    if DLOG then
        DLOG("pid_rules: wrapper circular_quality установлен (политика по процессам)")
    end
end

install_orch_pid_wrapper()
"""


def _render_lua_text() -> str:
    """ Собирает полный текст group_priors.lua из текущего состояния хранилища и поставки."""
    domain_table = build_domain_group_table()
    ip_table = build_ip_ranges_table()
    game_ip_table = build_game_ip_ranges_table()
    group_prior = build_group_prior_table()

    domain_lines = "".join(
        f"  [{_lua_quote(host)}] = {_lua_quote(group)},\n" for host, group in domain_table.items()
    )
    ip_range_lines = "".join(
        # "end" — зарезервированное слово Lua: ключ только в скобочной форме
        f"  {{start={row['start']}, [\"end\"]={row['end']}, group={_lua_quote(row['group'])}}},\n"
        for row in ip_table
    )
    game_range_lines = "".join(
        f"  {{start={row['start']}, [\"end\"]={row['end']}}},\n" for row in game_ip_table
    )
    group_prior_lines_parts: list[str] = []
    for askey in sorted(group_prior.keys()):
        inner = "".join(
            f"    [{_lua_quote(group)}] = {int(strat)},\n" for group, strat in sorted(group_prior[askey].items())
        )
        group_prior_lines_parts.append(f"  [{_lua_quote(askey)}] = {{\n{inner}  }},\n")
    group_prior_lines = "".join(group_prior_lines_parts)

    head = _LUA_TEMPLATE_HEAD.format(
        generated=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        domain_lines=domain_lines or "  -- empty\n",
        ip_range_lines=ip_range_lines or "  -- empty\n",
        game_range_lines=game_range_lines or "  -- empty\n",
        group_prior_lines=group_prior_lines or "  -- empty\n",
        pid_rules_block=pid_rules.render_lua_rules_block(
            pid_rules.get_policies(), enabled=pid_rules.is_enabled()
        ),
        direct_first_block=direct_first.render_lua_block(),
        game_lock_block=render_game_lock_block(),
    )
    # Порядок установки хуков важен: приоры -> hostkey UDP-игр -> direct-first
    # -> групповой лок game (снаружи direct-first: его mask/период работают в
    # пространстве группового ключа) -> политика по процессам (её обёртка
    # внешняя, подмена hostkey видна всем).
    return (
        head
        + _LUA_TEMPLATE_TAIL
        + _LUA_TEMPLATE_HOSTKEY
        + _LUA_TEMPLATE_DIRECT_FIRST
        + _LUA_TEMPLATE_GAME_LOCK
        + _LUA_TEMPLATE_PID
    )


def generate_group_priors_lua(path: str | Path) -> str:
    """Генерирует group_priors.lua по ``path`` и возвращает текст файла.

    Если файл уже существует с идентичным содержимым — не переписываем
    (генерация на реальной поставке даёт мегабайты, а движок стартует часто).
    Запись атомарная: tmp-файл + os.replace.
    """
    target = Path(path)
    text = _render_lua_text()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        if target.is_file() and target.read_text(encoding="utf-8") == text:
            return text
    except OSError:
        pass
    tmp = target.with_suffix(target.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(tmp, target)
    return text


def lua_init_arg_for(path: str | Path) -> str:
    """Значение для ``--lua-init=@<path>``: absolute path, прямые слеши, wordexp-safe кавычки.

    Как ``OrchestraRunner._learned_lua_config_arg``: winws2 читает @config через wordexp,
    поэтому путь с пробелами обязан быть в кавычках (shlex.quote).
    """
    normalized = os.path.abspath(str(path)).replace("\\", "/")
    return shlex.quote(normalized)


__all__ = [
    "GAME_IPSET_FILE_NAME",
    "GAME_LOCK_GROUP_KEY",
    "GAME_UNLOCK_FILE_NAME",
    "GROUP_PRIORS_LUA_NAME",
    "MAX_DOMAIN_GROUP_ENTRIES",
    "build_domain_group_table",
    "build_game_ip_ranges_table",
    "build_group_prior_table",
    "build_ip_ranges_table",
    "default_group_priors_lua_path",
    "game_ipset_source_files",
    "game_lock_enabled",
    "game_lock_unlock_fails",
    "game_ranges_source_files",
    "game_unlock_file_path",
    "generate_group_priors_lua",
    "lua_init_arg_for",
    "read_game_unlocked_servers",
    "render_game_lock_block",
]
