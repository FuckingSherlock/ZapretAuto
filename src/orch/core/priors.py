"""Приоры стратегий по группам целей (домены / AS / ipset) — задача 3 из docs/probes-and-priors.md.

Группы:
- ``group_for_host(host)`` -> ``"dom:" + nld_cut(host)`` (nld_cut из core/log_parser.py);
- ``group_for_ip(ip)`` -> ``"asn:AS<num>"`` / ``"ipset:<name>"`` / ``"ip:default"`` —
  диапазоны читаются из read-only поставки установки (``windivert.filter/windivert_part.*_AS*.txt``
  и ``lists/ipset-*.txt``, пути через ``orch.infra.layout.APPLICATION_PATHS``), кэш в модуле,
  lookup бинарным поиском по int-представлению IPv4.

Скоры хранятся поверх JSON-секции ``priors`` хранилища (storage.get_json_section/set_json_section,
тред-лок там же) в формате::

    {"network_profile": str,
     "groups": {group: {askey: {"<strat>": [ok, fail]}}}}

Группа ``"*"`` — глобальный fallback (суммируется в scores вместе со всеми остальными).

Публичный API: group_for_host, group_for_ip, ip_ranges, clear_ip_ranges_cache,
fetch_public_ip, detect_network_profile, get_network_profile, note_result, scores,
posterior, permutation_for, best_for.
"""

from __future__ import annotations

import ipaddress
import re
import threading
import urllib.request
from bisect import bisect_right

from orch.core.log_parser import nld_cut
from orch.infra import config as _config
from orch.infra import storage
from orch.infra.layout import APPLICATION_PATHS
from orch.infra.storage import SECTION_PRIORS

# Открыватель БЕЗ системного прокси: пробы/приоры обязаны мерить прямой путь,
# а env HTTP(S)_PROXY (sysproxy -> Karing и т.п.) уводил бы запросы через прокси
# и искажал результаты.
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# Глобальная группа-fallback inside секции priors: groups["*"].
GLOBAL_GROUP = "*"
# Сетевой профиль по умолчанию (когда public IP не удалось получить).
DEFAULT_NETWORK_PROFILE = "default"
# Группа для IP, не попавшего ни в один диапазон поставки.
IP_DEFAULT_GROUP = "ip:default"

# Валидный IPv4 (4 октета, каждый 0..255 — подстраховка поверх regex).
_IPV4_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")
# Имя файла windivert-части с AS номером: windivert_part.<...>_AS13335_v4_remote.txt
_WINDIVERT_AS_NAME_RE = re.compile(r"^windivert_part\..*_AS(\d+)_.*\.txt$", re.IGNORECASE)
# Диапазон внутри windivert-фильтра: (remoteAddr >= X and remoteAddr <= Y)
_WD_RANGE_RE = re.compile(
    r"remoteAddr\s*>=\s*(\d{1,3}(?:\.\d{1,3}){3})\s+and\s+remoteAddr\s*<=\s*(\d{1,3}(?:\.\d{1,3}){3})",
    re.IGNORECASE,
)
# Диапазон "a.b.c.d - e.f.g.h" в ipset-файле.
_DASH_RANGE_RE = re.compile(r"^(\d{1,3}(?:\.\d{1,3}){3})\s*-\s*(\d{1,3}(?:\.\d{1,3}){3})$")

DEFAULT_PUBLIC_IP_TIMEOUT_SEC = 5.0


# ─────────────────────────────────────────────────────────────────────────
# Группы
# ─────────────────────────────────────────────────────────────────────────

def group_for_host(host: str) -> str:
    """Группа домена: ``"dom:" + nld_cut(host)`` (для IP nld_cut возвращает его как есть)."""
    return "dom:" + nld_cut(str(host or ""))


def _ipv4_to_int(ip: str) -> Optional[int]:
    """str IPv4 -> int или None (строгая валидация octet'ов через ipaddress)."""
    m = _IPV4_RE.match(str(ip or "").strip())
    if not m:
        return None
    try:
        return int(ipaddress.IPv4Address(m.group(0)))
    except ValueError:
        return None


def _windivert_filter_dirs() -> list[Path]:
    """Каталоги windivert.filter: сначала read-only установка, затем зеркало движка."""
    dirs: list[Path] = []
    for candidate in (
        APPLICATION_PATHS.install_windivert_filter_dir,
        APPLICATION_PATHS.windivert_filter_dir,
    ):
        if candidate not in dirs:
            dirs.append(candidate)
    return dirs


def _lists_dirs() -> list[Path]:
    """Каталоги списков: сначала read-only установка, затем наш каталог списков."""
    dirs: list[Path] = []
    for candidate in (
        APPLICATION_PATHS.install_lists_dir,
        APPLICATION_PATHS.lists_dir,
    ):
        if candidate not in dirs:
            dirs.append(candidate)
    return dirs


def _parse_windivert_as_file(path: Path, label: str, out: list[tuple[int, int, str]]) -> None:
    """Парсит windivert_part.*_AS*.txt: диапазоны remoteAddr >= X and remoteAddr <= Y."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    for lo, hi in _WD_RANGE_RE.findall(text):
        a = _ipv4_to_int(lo)
        b = _ipv4_to_int(hi)
        if a is None or b is None:
            continue
        if b < a:
            a, b = b, a
        out.append((a, b, label))


def _parse_ipset_file(path: Path, label: str, out: list[tuple[int, int, str]]) -> None:
    """Парсит lists/ipset-*.txt: CIDR / одиночный IPv4 / диапазон "a-b" (IPv6 строки пропускаем)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if ":" in line:
            continue  # IPv6 — не поддерживаем (группировка по IPv4)
        if "/" in line:
            try:
                net = ipaddress.IPv4Network(line, strict=False)
            except ValueError:
                continue
            out.append((int(net.network_address), int(net.broadcast_address), label))
            continue
        m = _DASH_RANGE_RE.match(line)
        if m:
            a = _ipv4_to_int(m.group(1))
            b = _ipv4_to_int(m.group(2))
            if a is not None and b is not None:
                if b < a:
                    a, b = b, a
                out.append((a, b, label))
            continue
        v = _ipv4_to_int(line)
        if v is not None:
            out.append((v, v, label))


class _SortedRanges:
    """Отсортированный по start список диапазонов + индексы для бинарного поиска."""

    __slots__ = ("ranges", "starts", "max_end")

    def __init__(self, ranges: list[tuple[int, int, str]]) -> None:
        self.ranges = sorted(ranges, key=lambda r: (r[0], r[1], r[2]))
        self.starts = [r[0] for r in self.ranges]
        self.max_end: list[int] = []
        current = -1
        for _, end, _ in self.ranges:
            if end > current:
                current = end
            self.max_end.append(current)

    def lookup(self, ip_int: int) -> Optional[str]:
        """Метка первого (с наибольшим start) диапазона, содержащего ip_int, или None."""
        idx = bisect_right(self.starts, ip_int) - 1
        while idx >= 0 and self.max_end[idx] >= ip_int:
            start, end, label = self.ranges[idx]
            if start <= ip_int <= end:
                return label
            idx -= 1
        return None


_RANGES_LOCK = threading.RLock()
# Кэш: ключ — кортеж каталогов-источников (при смене layout кэш сам инвалидируется).
_RANGES_CACHE_KEY: Optional[tuple[str, ...]] = None
_ASN_RANGES: Optional[_SortedRanges] = None
_IPSET_RANGES: Optional[_SortedRanges] = None
_MERGED_RANGES: Optional[list[tuple[int, int, str]]] = None


def _load_ip_ranges() -> tuple[_SortedRanges, _SortedRanges, list[tuple[int, int, str]]]:
    """Читает диапазоны из поставки (read-only) и строит отсортированные структуры. Кэш в модуле."""
    global _RANGES_CACHE_KEY, _ASN_RANGES, _IPSET_RANGES, _MERGED_RANGES
    wd_dirs = _windivert_filter_dirs()
    lists_dirs = _lists_dirs()
    key = tuple(str(d) for d in (*wd_dirs, *lists_dirs))
    with _RANGES_LOCK:
        if _RANGES_CACHE_KEY == key and _ASN_RANGES is not None and _IPSET_RANGES is not None:
            return _ASN_RANGES, _IPSET_RANGES, _MERGED_RANGES or []
        asn_raw: list[tuple[int, int, str]] = []
        ipset_raw: list[tuple[int, int, str]] = []
        seen_as: set[str] = set()
        for directory in wd_dirs:
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("windivert_part.*_AS*.txt")):
                m = _WINDIVERT_AS_NAME_RE.match(path.name)
                if not m or path.name in seen_as:
                    continue
                seen_as.add(path.name)
                _parse_windivert_as_file(path, f"asn:AS{m.group(1)}", asn_raw)
        seen_ipset: set[str] = set()
        for directory in lists_dirs:
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("ipset-*.txt")):
                if path.name in seen_ipset:
                    continue
                seen_ipset.add(path.name)
                name = path.name
                if name.startswith("ipset-"):
                    name = name[len("ipset-"):]
                if name.endswith(".txt"):
                    name = name[: -len(".txt")]
                _parse_ipset_file(path, f"ipset:{name}", ipset_raw)
        asn_sorted = _SortedRanges(asn_raw)
        ipset_sorted = _SortedRanges(ipset_raw)
        merged = sorted([*asn_raw, *ipset_raw], key=lambda r: (r[0], 0 if r[2].startswith("asn:") else 1, r[1], r[2]))
        _ASN_RANGES = asn_sorted
        _IPSET_RANGES = ipset_sorted
        _MERGED_RANGES = merged
        _RANGES_CACHE_KEY = key
        return asn_sorted, ipset_sorted, merged


def clear_ip_ranges_cache() -> None:
    """Сбрасывает модульный кэш диапазонов (тесты/смена layout)."""
    global _RANGES_CACHE_KEY, _ASN_RANGES, _IPSET_RANGES, _MERGED_RANGES
    with _RANGES_LOCK:
        _RANGES_CACHE_KEY = None
        _ASN_RANGES = None
        _IPSET_RANGES = None
        _MERGED_RANGES = None


def ip_ranges() -> list[tuple[int, int, str]]:
    """Все диапазоны поставки (AS + ipset) одним списком, отсортированным по start.

    Каждый элемент — ``(start_int, end_int, group)``. AS-диапазоны при равном start
    идут раньше ipset (приоритет AS), что учитывает и lua-таблица в lua_priors.
    """
    return list(_load_ip_ranges()[2])


def group_for_ip(ip: str) -> str:
    """Группа IP: ``asn:AS<num>`` (приоритет) -> ``ipset:<name>`` -> ``ip:default``."""
    ip_int = _ipv4_to_int(ip)
    if ip_int is None:
        return IP_DEFAULT_GROUP
    asn_ranges, ipset_ranges, _ = _load_ip_ranges()
    label = asn_ranges.lookup(ip_int)
    if label is None:
        label = ipset_ranges.lookup(ip_int)
    return label or IP_DEFAULT_GROUP


# ─────────────────────────────────────────────────────────────────────────
# Public IP и сетевой профиль
# ─────────────────────────────────────────────────────────────────────────

def fetch_public_ip(endpoints: Iterable[str], timeout: float = DEFAULT_PUBLIC_IP_TIMEOUT_SEC) -> Optional[str]:
    """Первый живой endpoint из списка возвращает валидный IPv4 -> str, иначе None.

    stdlib urllib, GET по очереди, таймаут на каждый запрос. Сеть не обязательна:
    любой фейл/невалидный ответ просто переходит к следующему endpoint.
    """
    for endpoint in endpoints or ():
        url = str(endpoint or "").strip()
        if not url:
            continue
        try:
            request = urllib.request.Request(
                url,
                headers={"User-Agent": "orchestra-priors/1.0", "Accept": "text/plain"},
            )
            with _DIRECT_OPENER.open(request, timeout=max(0.1, float(timeout))) as response:
                body = response.read(128).decode("ascii", errors="replace")
        except Exception:
            continue
        token = body.strip().split()[0] if body.strip() else ""
        if _ipv4_to_int(token) is not None:
            return token
    return None


def default_priors_section() -> dict[str, Any]:
    """Каноничная пустая секция priors."""
    return {"network_profile": DEFAULT_NETWORK_PROFILE, "groups": {}}


def get_priors_section() -> dict[str, Any]:
    """Читает секцию priors из хранилища (с дефолтами и нормализацией формы)."""
    raw = storage.get_json_section(SECTION_PRIORS, None)
    if not isinstance(raw, dict):
        return default_priors_section()
    section = default_priors_section()
    profile = raw.get("network_profile")
    section["network_profile"] = str(profile) if profile else DEFAULT_NETWORK_PROFILE
    groups = raw.get("groups")
    if isinstance(groups, dict):
        section["groups"] = dict(groups)
    return section


def get_network_profile() -> str:
    """Текущий сохранённый сетевой профиль (или "default")."""
    return str(get_priors_section().get("network_profile") or DEFAULT_NETWORK_PROFILE)


def detect_network_profile() -> str:
    """Определяет сетевой профиль: public IP -> group_for_ip -> запись в секцию priors.

    Результат пишется в ``priors.network_profile``; фолбэк — ``"default"``.
    """
    cfg = _config.get_config()
    timeout = float(cfg.probes_timeout_sec or DEFAULT_PUBLIC_IP_TIMEOUT_SEC)
    ip = fetch_public_ip(cfg.probes_public_ip_endpoints, timeout=timeout)
    profile = group_for_ip(ip) if ip else DEFAULT_NETWORK_PROFILE
    section = get_priors_section()
    section["network_profile"] = profile
    storage.set_json_section(SECTION_PRIORS, section)
    return profile


# ─────────────────────────────────────────────────────────────────────────
# Скоры стратегий (секция priors)
# ─────────────────────────────────────────────────────────────────────────

def note_result(group: str, askey: str, strategy: int, ok: bool) -> bool:
    """Записывает результат ``[ok, fail] += 1`` для (group, askey, strategy) в секцию priors.

    Read-modify-write через storage.get_json_section/set_json_section (тред-лок в storage).
    """
    group_name = str(group or GLOBAL_GROUP)
    askey_name = str(askey or "tls")
    try:
        strat = int(strategy)
    except (TypeError, ValueError):
        return False
    section = get_priors_section()
    groups = section["groups"]
    if not isinstance(groups, dict):
        groups = {}
        section["groups"] = groups
    group_data = groups.get(group_name)
    if not isinstance(group_data, dict):
        group_data = {}
        groups[group_name] = group_data
    per_askey = group_data.get(askey_name)
    if not isinstance(per_askey, dict):
        per_askey = {}
        group_data[askey_name] = per_askey
    key = str(strat)
    pair = per_askey.get(key)
    if isinstance(pair, (list, tuple)) and len(pair) == 2:
        try:
            ok_count, fail_count = int(pair[0]), int(pair[1])
        except (TypeError, ValueError):
            ok_count, fail_count = 0, 0
    else:
        ok_count, fail_count = 0, 0
    if ok:
        ok_count += 1
    else:
        fail_count += 1
    per_askey[key] = [ok_count, fail_count]
    return storage.set_json_section(SECTION_PRIORS, section)


def note_result_counts(group: str, askey: str, strategy: int, ok_count: int, fail_count: int) -> bool:
    """Bulk-вариант note_result: сразу ``[ok, fail] += (ok_count, fail_count)``.

    Для сидирования приоров из импортированной истории (тысячи событий
    одним read-modify-write, а не тысячей отдельных).
    """
    group_name = str(group or GLOBAL_GROUP)
    askey_name = str(askey or "tls")
    try:
        strat = int(strategy)
        ok_n = max(0, int(ok_count))
        fail_n = max(0, int(fail_count))
    except (TypeError, ValueError):
        return False
    if ok_n == 0 and fail_n == 0:
        return True
    section = get_priors_section()
    groups = section.setdefault("groups", {})
    if not isinstance(groups, dict):
        groups = {}
        section["groups"] = groups
    group_data = groups.setdefault(group_name, {})
    if not isinstance(group_data, dict):
        group_data = {}
        groups[group_name] = group_data
    per_askey = group_data.setdefault(askey_name, {})
    if not isinstance(per_askey, dict):
        per_askey = {}
        group_data[askey_name] = per_askey
    key = str(strat)
    pair = per_askey.get(key)
    cur_ok, cur_fail = 0, 0
    if isinstance(pair, (list, tuple)) and len(pair) == 2:
        try:
            cur_ok, cur_fail = int(pair[0]), int(pair[1])
        except (TypeError, ValueError):
            cur_ok, cur_fail = 0, 0
    per_askey[key] = [cur_ok + ok_n, cur_fail + fail_n]
    return storage.set_json_section(SECTION_PRIORS, section)


def scores(askey: str, beta: float = 2.0) -> dict[int, tuple[int, int]]:
    """Сумма [ok, fail] по ВСЕМ группам секции priors для askey, включая глобальную ``"*"``.

    Возвращает ``{strategy: (ok, fail)}``. ``beta`` в сумме не участвует — он добавляется
    в posterior; параметр оставлен в сигнатуре для единообразия с permutation_for.
    """
    section = get_priors_section()
    groups = section.get("groups")
    if not isinstance(groups, dict):
        return {}
    total: dict[int, list[int]] = {}
    for group_data in groups.values():
        if not isinstance(group_data, dict):
            continue
        per_askey = group_data.get(askey)
        if not isinstance(per_askey, dict):
            continue
        for strat_key, pair in per_askey.items():
            try:
                strat = int(strat_key)
            except (TypeError, ValueError):
                continue
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                continue
            try:
                ok_count, fail_count = int(pair[0]), int(pair[1])
            except (TypeError, ValueError):
                continue
            acc = total.setdefault(strat, [0, 0])
            acc[0] += ok_count
            acc[1] += fail_count
    return {strat: (pair[0], pair[1]) for strat, pair in total.items()}


def posterior(ok: int, fail: int, beta: float) -> float:
    """Beta-posterior доли успехов: (ok + beta) / (ok + fail + 2*beta)."""
    beta = float(beta)
    ok = int(ok)
    fail = int(fail)
    denominator = ok + fail + 2.0 * beta
    if denominator <= 0:
        return 0.5
    return (ok + beta) / denominator


def permutation_for(askey: str, count: int, beta: Optional[float] = None) -> dict[int, int]:
    """Перестановка номеров стратегий 1..count по posterior desc: ``{старый номер: новый номер}``.

    Сортировка стабильная (тай-брейк — исходный порядок номеров). Если секция priors
    пустая (нет ни одной группы) — возвращает ``{}`` (ничего не меняем).
    """
    try:
        count = int(count)
    except (TypeError, ValueError):
        return {}
    if count <= 0:
        return {}
    section = get_priors_section()
    groups = section.get("groups")
    if not isinstance(groups, dict) or not groups:
        return {}
    if beta is None:
        beta = float(_config.get_config().priors_beta)
    totals = scores(askey, beta)

    def _post(strat: int) -> float:
        ok, fail = totals.get(strat, (0, 0))
        return posterior(ok, fail, beta)

    # sorted стабилен: при равном posterior порядок 1..count сохраняется.
    order = sorted(range(1, count + 1), key=lambda strat: -_post(strat))
    return {old_no: new_no for new_no, old_no in enumerate(order, start=1)}


def best_for(group: str, askey: str, beta: Optional[float] = None) -> Optional[int]:
    """Стратегия с максимальным posterior для (group, askey) или None, если данных нет.

    Тай-брейк — меньший номер стратегии.
    """
    if beta is None:
        beta = float(_config.get_config().priors_beta)
    section = get_priors_section()
    groups = section.get("groups")
    if not isinstance(groups, dict):
        return None
    group_data = groups.get(group)
    if not isinstance(group_data, dict):
        return None
    per_askey = group_data.get(askey)
    if not isinstance(per_askey, dict) or not per_askey:
        return None
    best_strategy: Optional[int] = None
    best_post = -1.0
    for strat_key, pair in per_askey.items():
        try:
            strat = int(strat_key)
        except (TypeError, ValueError):
            continue
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        try:
            post = posterior(int(pair[0]), int(pair[1]), beta)
        except (TypeError, ValueError):
            continue
        if best_strategy is None or post > best_post or (post == best_post and strat < best_strategy):
            best_post = post
            best_strategy = strat
    return best_strategy


__all__ = [
    "DEFAULT_NETWORK_PROFILE",
    "DEFAULT_PUBLIC_IP_TIMEOUT_SEC",
    "GLOBAL_GROUP",
    "IP_DEFAULT_GROUP",
    "best_for",
    "clear_ip_ranges_cache",
    "default_priors_section",
    "detect_network_profile",
    "fetch_public_ip",
    "get_network_profile",
    "get_priors_section",
    "group_for_host",
    "group_for_ip",
    "ip_ranges",
    "note_result",
    "note_result_counts",
    "permutation_for",
    "posterior",
    "scores",
]
