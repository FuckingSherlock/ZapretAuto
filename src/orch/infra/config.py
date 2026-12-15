"""Конфигурация приложения-оркестратора: config.toml + корни путей.

Замена config.config / config.runtime_layout из zapretgui: то, что нужно
отдельному приложению — zapret_root read-only установки, адрес локального API
и фичи-переключатели. Свои pyproject/зависимости не затрагиваются.
"""

from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Переопределение корня проекта (тесты/сборка). Без переменной корень
# вычисляется от location этого файла: src/orch/infra/config.py -> три уровня вверх.
PROJECT_ROOT_ENV = "ORCH_PROJECT_ROOT"

CONFIG_FILE_NAME = "config.toml"
DATA_DIR_NAME = "data"

DEFAULT_ZAPRET_ROOT = ""
_LEGACY_ZAPRET_ROOT = Path("C:/Zapret/Dev")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8790
DEFAULT_UPDATE_REPOSITORY = "FuckingSherlock/ZapretAuto"

# Дефолтный exclude-лист probe-learning (docs/probe-driven-learning.md §v1,
# «Ограничения безопасности»): античит-домены, активные пробы по которым
# запрещены — антибот может забанить за «подозрительные» TLS-рукопожатия.
# Совпадение по suffix: ``ac.ea.com`` накрывает и ``eaanticheat.ac.ea.com``.
# Банки/платёжки — по месту: пользователь дописывает в config.toml
# (``[probes.learning].exclude``) или в ``exclude_file``.
DEFAULT_LEARN_PROBE_EXCLUDE: tuple[str, ...] = (
    "eaanticheat.ac.ea.com",
    "ac.ea.com",
    "easyanticheat.games",
    "battleeye.com",
)


def project_root() -> Path:
    """Корень приложения (рядом лежат config.toml и data/)."""
    override = str(os.environ.get(PROJECT_ROOT_ENV) or "").strip()
    if override:
        return Path(override)
    if getattr(sys, "frozen", False):
        # Конфиг и данные лежат рядом с exe, отдельно от каталога ресурсов PyInstaller.
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[3]


def resolve_zapret_root(value: str, app_root: Path) -> Path:
    """Пустой путь = движок поставки. Валидный прежний каталог всегда приоритетнее."""
    bundled = app_root / "_runtime" / "engine"
    value = value.strip()
    if not value:
        return bundled
    external = Path(value)
    if not external.is_absolute():
        external = app_root / external
    # В ZIP до 0.1.2 этот путь был шаблонным. Невалидный пользовательский путь
    # не подменяем молча; исключение только для прежнего отсутствующего дефолта.
    if external == _LEGACY_ZAPRET_ROOT and not (external / "exe" / "winws2.exe").is_file():
        return bundled
    return external


def config_path() -> Path:
    return project_root() / CONFIG_FILE_NAME


def data_dir() -> Path:
    """Каталог собственного хранилища приложения: sqlite, логи, зеркало движка."""
    return project_root() / DATA_DIR_NAME


@dataclass(frozen=True, slots=True)
class ProcessRule:
    """Одно правило [[process_rules.rules]]: regex по полному пути exe процесса.

    Regex компилируется лениво в ``orch.core.process_rules``: битый паттерн
    выключает правило с логом, но не роняет весь конфиг.
    """

    name: str
    pattern: str
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class EngineInstanceConfig:
    """Один ``[[engines.instances]]``: экземпляр движка со своим набором портов.

    Значения — «сырые» нормализованные строки-токены портов (``"443"``,
    ``"50000-50100"``): infra не знает семантики WinDivert, разбор/валидацию
    дизъюнктности делает ``orch.core.engine_instances`` на старте. Пустой
    набор по протоколу = экземпляр этот протокол не захватывает; валидация
    запрещает только полностью пустые наборы (tcp и udp оба пусты).
    """

    name: str
    enabled: bool = True
    tcp_ports: tuple[str, ...] = ()
    udp_ports: tuple[str, ...] = ()
    # Захватывать встречный поток (--wf-*-in теми же портами). У игрового
    # инстанса выключен: входящие пакеты идут прямо в стек
    # (docs/reference/game-preset-notes.md §1).
    capture_inbound: bool = True
    # Базовые имена разрешённых --wf-raw-part поставки (без префикса
    # ``windivert_part.`` и суффикса ``.txt``); остальные raw-part строки
    # из конфига поставки вырезаются при генерации runtime-конфига.
    raw_parts: tuple[str, ...] = ()
    # Python-сторона обучения (LOCK/UNLOCK/history). У игрового инстанса
    # выключено: движок-сайд lua работает как есть, но runner не трогает
    # общий settings.sqlite3 (два инстанса не перетирают локи друг друга).
    learning_enabled: bool = True


# Дефолт деления «общее/игры» из docs/engine-instances.md (таблицы портов).
# Применяется, когда [engines].enabled = true, а [[engines.instances]] нет.
DEFAULT_ENGINE_INSTANCES: tuple[EngineInstanceConfig, ...] = (
    EngineInstanceConfig(
        name="general",
        tcp_ports=("80", "443", "2053", "2083", "2087", "2096", "8443"),
        udp_ports=("443", "53", "3478", "19302", "19294-19344", "50000-50100"),
        capture_inbound=True,
        raw_parts=("stun_bidirectional", "discord_bidirectional", "quic_bidirectional"),
        learning_enabled=True,
    ),
    EngineInstanceConfig(
        name="games",
        tcp_ports=("9000", "27015-27200"),
        udp_ports=("5056", "27002", "27015-27200"),
        capture_inbound=False,
        raw_parts=(),
        learning_enabled=False,
    ),
)


def _port_tokens(value: Any) -> tuple[str, ...]:
    """Строка/список портов → нормализованные токены ``"N"`` / ``"N-M"``.

    Мусор не роняет чтение конфига: битые токены отбрасываются, границы
    клампятся в 1..65535, перевёрнутый диапазон выравнивается. Порядок —
    по возрастанию первого порта (стабильные runtime-конфиги и сообщения).
    """
    if isinstance(value, str):
        items = re.split(r"[,\s;]+", value)
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return ()
    ranges: list[tuple[int, int]] = []
    for item in items:
        text = str(item).strip()
        if not text:
            continue
        start, _sep, end = text.partition("-")
        try:
            lo = int(start.strip())
            hi = int(end.strip()) if end.strip() else lo
        except (ValueError, TypeError):
            continue
        lo = max(1, min(lo, 65535))
        hi = max(1, min(hi, 65535))
        if hi < lo:
            lo, hi = hi, lo
        ranges.append((lo, hi))
    ranges.sort()
    # Схлопывание пересекающихся/смежных диапазонов и дублей.
    merged: list[list[int]] = []
    for lo, hi in ranges:
        if merged and lo <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    return tuple(f"{lo}-{hi}" if lo != hi else f"{lo}" for lo, hi in merged)


def _port_tokens_explicit(value: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    """``_port_tokens`` с дефолтом: пусто/мусор -> ``default``.

    Нужен там, где пустой список не означает «ничего не исключать»
    (``[game].exclude_ports``: отсутствие ключа = дефолт 443/80, а не «пусто»).
    """
    tokens = _port_tokens(value)
    return tokens or tuple(str(item) for item in default)


def _game_processes(value: Any) -> tuple[str, ...]:
    """``[game].processes`` -> basenames exe в нижнем регистре (без путей/дублей).

    Списка игровых процессов в коде нет — он приходит только из config.toml
    (док: «оба правила — конфигурация, не хардкод»). Строковая форма — имена
    через запятую/пробел; из массива можно давать полный путь: берётся
    последний компонент (``C:\\Games\\Apex\\r5apex.exe`` -> ``r5apex.exe``).
    """
    if isinstance(value, str):
        items: list[Any] = re.split(r"[,\s;]+", value)
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return ()
    names: list[str] = []
    seen: set[str] = set()
    for item in items:
        base = (
            str(item)
            .strip()
            .strip('"')
            .strip("'")
            .replace("\\", "/")
            .rsplit("/", 1)[-1]
            .strip()
            .lower()
        )
        if not base or base in seen:
            continue
        seen.add(base)
        names.append(base)
    return tuple(names)


def _group_names(value: Any) -> tuple[str, ...]:
    """Имена групп целей -> нормализованный кортеж (``[direct_first].groups``).

    Принимает и массив (``["game", "dom:ea.com"]``), и строку-список
    (``"game, dom:ea.com"``). Регистр и пробелы нормализуются (группы в
    ``ORCH_DOMAIN_GROUP``/``ORCH_IP_RANGES`` всегда в нижнем регистре), дубли и
    пустые элементы отбрасываются, порядок — как в файле (детерминированная
    lua-эмиссия не зависит от порядка, но пользователь видит свой список).
    """
    if isinstance(value, str):
        items: list[Any] = re.split(r"[,\s;]+", value)
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return ()
    names: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item).strip().lower()
        if not text or text in seen:
            continue
        seen.add(text)
        names.append(text)
    return tuple(names)


def _proto_tokens(value: Any) -> tuple[str, ...]:
    """``[direct_first].proto`` -> подмножество ``("tcp", "udp")`` в этом порядке.

    Пустое/мусорное значение -> оба протокола: «протокол не указан» значит
    «оба» (так же терпимо, как остальные секции: config.toml — файл
    пользователя). Неизвестные токены (``icmp``, ``sctp``) отбрасываются.
    """
    if isinstance(value, str):
        items: list[Any] = re.split(r"[,\s;]+", value)
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = []
    found = {str(item).strip().lower() for item in items}
    protos = tuple(proto for proto in ("tcp", "udp") if proto in found)
    return protos or ("tcp", "udp")


def _engine_instances(value: Any, engines_enabled: bool) -> tuple[EngineInstanceConfig, ...]:
    """``[[engines.instances]]`` → кортеж EngineInstanceConfig.

    При выключенной фиче — всегда пусто (один движок, как раньше). При
    включённой и пустой секции — дефолт docs/engine-instances.md. Битые
    записи (без имени или с мусорным именем) отбрасываются, как и в остальных
    секциях: config.toml — файл пользователя, приложение обязано стартовать.
    """
    if not engines_enabled:
        return ()
    if not isinstance(value, (list, tuple)):
        return DEFAULT_ENGINE_INSTANCES
    instances: list[EngineInstanceConfig] = []
    seen_names: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            continue
        name = _as_str(item.get("name"), "").strip().lower()
        if not name or not re.fullmatch(r"[a-z0-9_-]+", name) or name in seen_names:
            continue
        seen_names.add(name)
        raw_parts_raw = item.get("raw_parts")
        if isinstance(raw_parts_raw, (list, tuple)):
            raw_parts = tuple(
                str(part).strip() for part in raw_parts_raw if str(part).strip()
            )
        else:
            raw_parts = ()
        instances.append(
            EngineInstanceConfig(
                name=name,
                enabled=_as_bool(item.get("enabled"), True),
                tcp_ports=_port_tokens(item.get("tcp_ports")),
                udp_ports=_port_tokens(item.get("udp_ports")),
                capture_inbound=_as_bool(item.get("capture_inbound"), True),
                raw_parts=raw_parts,
                learning_enabled=_as_bool(item.get("learning_enabled"), True),
            )
        )
    if not instances:
        return DEFAULT_ENGINE_INSTANCES
    return tuple(instances)


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Значения config.toml c дефолтами (см. config.toml в корне проекта)."""

    zapret_root: str = DEFAULT_ZAPRET_ROOT
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    discord_restart_enabled: bool = True
    auto_restart_engine_on_exit: bool = False
    # [probes]
    probes_enabled: bool = True
    probes_interval_sec: int = 30
    probes_concurrency: int = 24
    probes_timeout_sec: int = 5
    probes_max_targets: int = 40
    probes_baseline_port_min: int = 41000
    probes_baseline_port_max: int = 41015
    probes_doh_endpoints: tuple[str, ...] = (
        "https://cloudflare-dns.com/dns-query",
        "https://dns.google/dns-query",
    )
    probes_public_ip_endpoints: tuple[str, ...] = (
        "https://checkip.amazonaws.com",
        "https://api.ipify.org",
    )
    # [probes.learning] (docs/probe-driven-learning.md §v1): probe-driven learning —
    # на FAIL-стрик TLS-хоста сервис гонит пробную пачку через движок. Дефолты
    # см. [probes.learning] в config.toml.
    probes_learning_enabled: bool = True
    probes_learning_trigger_fails: int = 3
    probes_learning_window_sec: int = 120
    probes_learning_pacing_sec: float = 1.5
    probes_learning_max_attempts: int = 40
    probes_learning_cooldown_sec: int = 900
    probes_learning_max_parallel_hosts: int = 2
    probes_learning_hourly_budget: int = 30
    probes_learning_exclude: tuple[str, ...] = DEFAULT_LEARN_PROBE_EXCLUDE
    probes_learning_exclude_file: str = ""
    # [priors]
    priors_enabled: bool = True
    priors_park_after_fails: int = 12
    priors_park_hours: float = 6.0
    priors_beta: float = 2.0
    # [locks]: пороги автолока — сколько подряд идущих SUCCESS до auto-LOCK
    # (по коду runner порог сравнивается со счётчиком успехов; имя lock_fails_* —
    # контракт settings API, см. commands.py).
    lock_fails_tcp: int = 3
    lock_fails_udp: int = 1
    # [direct_ok]: гистерезис снятия (подряд FAIL до снятия), кулдаун ре-адда
    # после снятия и минимальный интервал между direct_ok-рестартами движка.
    direct_ok_remove_fails: int = 3
    direct_ok_readd_cooldown_sec: int = 600
    direct_ok_apply_min_interval_sec: int = 300
    # [direct_ok] direct-fallback (docs/direct-fallback.md): «обход хуже ничего» —
    # по цели вне direct_ok идут FAIL подряд без единого SUCCESS: не меньше
    # fallback_fail_streak и непрерывно дольше fallback_after_sec. Тогда цель
    # ставится на короткую паузу обучения fallback_hold_sec (повторный фоллбэк
    # удваивает срок, максимум сутки — кламп в core/direct.py): это восстановление
    # доступности, а не ссылка на полдня.
    direct_ok_fallback_fail_streak: int = 12
    direct_ok_fallback_after_sec: int = 60
    direct_ok_fallback_hold_sec: int = 1800
    # [dns] (docs/dns-policy.md): детектор спуфа системного DNS ([DNS-MISMATCH])
    # + пиннинг DoH→ipset (core/dns_policy.py). mode: system — не трогаем
    # системный резолвер (внешний менеджер/донор); doh/own — не реализованы
    # (заглушка core/dns_policy.apply_system_resolver_mode, по доку — «опция,
    # а не по умолчанию»); pin_hosts — чьи DoH-ответы пиннятся в
    # data/lists/doh-pinned.ipset; pin_mismatched — пиннить и все расхождения.
    dns_enabled: bool = True
    dns_mode: str = "system"
    dns_interval_sec: int = 60
    dns_pin_hosts: tuple[str, ...] = ()
    dns_pin_mismatched: bool = False
    # [pass_first] independent of periodic Direct-first groups and probes.
    pass_first_enabled: bool = False
    # [direct_first] (docs/probe-driven-learning.md §5.2): первая попытка за
    # период для целей перечисленных групп — всегда ``pass`` (direct),
    # независимо от закреплённой стратегии; не пустило — обычная ротация.
    # groups = [] (дефолт) — фича выключена, поведение движка прежнее.
    direct_first_groups: tuple[str, ...] = ()
    direct_first_period_sec: int = 600
    direct_first_proto: tuple[str, ...] = ("tcp", "udp")
    # [game] (docs/probe-driven-learning.md §5, «Обнаружение игровых серверов»):
    # профиль игры для автообнаружения серверов. Только из конфига — списков
    # процессов/портов в коде нет. Пустой processes = обнаружение выключено.
    game_processes: tuple[str, ...] = ()
    game_ports: tuple[str, ...] = ()
    game_exclude_ports: tuple[str, ...] = ("443", "80")
    # [game_lock] (docs/probe-driven-learning.md §5, правило 1): групповой лок
    # группы "game" — все цели группы (IP из игровых диапазонов, слепые hostkey)
    # делят один набор стратегий и один лок (синтетический ключ "orchgame").
    # unlock_fails — предохранитель: сколько подряд FAIL одного сервера под
    # действующим групповым локом выводят его из группы (точечный авто-unlock,
    # дальше учится самостоятельно, exclusion персистится в user-списке).
    # Дефолт AppConfig — False (фича выключена, поведение движка прежнее);
    # config.toml поставки включает её явно.
    game_lock_enabled: bool = False
    game_lock_unlock_fails: int = 3
    # [process_rules]
    process_rules_enabled: bool = True
    process_rules_interval_sec: float = 2.0
    process_rules_rules: tuple[ProcessRule, ...] = ()
    # [process_rules.policies]: имя процесса (basename exe, lower) -> политика
    # "auto" | "pass" | "strategy:<N>" (docs/process-attribution.md §2 §3). Сырые
    # значения из файла: нормализацию/валидацию делает core/pid_rules (infra не
    # зависит от core). Пусто — политика по процессам не применяется.
    process_rules_policies: dict[str, str] = field(default_factory=dict)
    # [gui]: окно Qt-GUI. false = без окна, только трей (серверный режим);
    # layout.activate и сервис поднимаются одинаково в обоих режимах.
    gui_enabled: bool = True
    # [gui] shell: какая оболочка GUI у демона. qt — прежний путь (окно+трей
    # в главном потоке процесса демона); electron — оболочка отдельным
    # дочерним процессом (супервизор orch.infra.shell_supervisor, связь по
    # HTTP через ORCH_API_URL); none — headless-демон без оболочки (выход —
    # только /api/app/exit). Недопустимое значение молча не игнорируется:
    # WARNING в лог и откат на qt (файл пользователя обязан стартовать).
    gui_shell: str = "qt"
    # [gui] shell_exe: явный путь к исполняемому файлу оболочки.
    # Пусто — resolve_shell_command находит оболочку по раскладке сборки.
    shell_exe: str = ""
    # [engines] (docs/engine-instances.md, фазы 1-3): несколько экземпляров
    # движка с дизъюнктными фильтрами WinDivert. False/секции нет — один
    # движок, поведение ровно как раньше (обратная совместимость).
    engines_enabled: bool = False
    # Спеки экземпляров (только при engines_enabled); дизъюнктность портов
    # валидируется на старте в orch.core.engine_instances.
    engine_instances: tuple[EngineInstanceConfig, ...] = ()
    # [updates] repository: публичный репозиторий релизов GitHub (owner/name).
    # Пустая строка отключает проверку.
    update_repository: str = DEFAULT_UPDATE_REPOSITORY


def _as_str(value: Any, default: str) -> str:
    if value is None:
        return str(default or "")
    return str(value).strip()


def _as_int(value: Any, default: int, *, minimum: int | None = None, maximum: int | None = None) -> int:
    try:
        result = int(value)  # type: ignore[arg-type]
    except Exception:
        result = int(default)
    if minimum is not None:
        result = max(minimum, result)
    if maximum is not None:
        result = min(maximum, result)
    return result


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False
    return bool(default)


def _as_dns_mode(value: Any) -> str:
    """[dns] mode: ``system`` | ``doh`` | ``own``; пусто/мусор -> ``system``."""
    text = _as_str(value, "system").lower()
    return text if text in {"system", "doh", "own"} else "system"


def _as_gui_shell(value: Any) -> str:
    """[gui] shell: ``qt`` | ``electron`` | ``none``; иное -> ``qt`` + WARNING.

    Локальный импорт логгера: orch.infra.logger сам импортирует этот модуль
    (data_dir) на верхнем уровне — модульный импорт отсюда был бы циклом.
    """
    text = _as_str(value, "qt").lower()
    if text in {"qt", "electron", "none"}:
        return text
    try:
        from orch.infra.logger import log

        log(f"[gui] shell: недопустимое значение {text!r} — откат на qt", "WARNING", "config")
    except Exception:
        pass  # логгер недоступен — значение всё равно нормализовано
    return "qt"


def load_config(path: str | Path | None = None) -> AppConfig:
    """Читает config.toml; отсутствующие/битые ключи берутся из дефолтов.

    config.toml — файл пользователя, приложение обязано стартовать даже
    при его отсутствии или лишних/некорректных ключах.
    """
    file_path = Path(path) if path is not None else config_path()
    raw: dict[str, Any] = {}
    if file_path.is_file():
        try:
            loaded = tomllib.loads(file_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            raw = {}
    probes_raw = raw.get("probes") if isinstance(raw.get("probes"), dict) else {}
    # [probes.learning] — подсекция [probes]: параметры probe-learning живут
    # внутри probes-секции, отдельной секции [probe_learning] нет.
    learning_raw = probes_raw.get("learning") if isinstance(probes_raw.get("learning"), dict) else {}
    priors_raw = raw.get("priors") if isinstance(raw.get("priors"), dict) else {}
    locks_raw = raw.get("locks") if isinstance(raw.get("locks"), dict) else {}
    direct_ok_raw = raw.get("direct_ok") if isinstance(raw.get("direct_ok"), dict) else {}
    dns_raw = raw.get("dns") if isinstance(raw.get("dns"), dict) else {}
    pass_first_raw = raw.get("pass_first") if isinstance(raw.get("pass_first"), dict) else {}
    direct_first_raw = (
        raw.get("direct_first") if isinstance(raw.get("direct_first"), dict) else {}
    )
    game_raw = raw.get("game") if isinstance(raw.get("game"), dict) else {}
    game_lock_raw = raw.get("game_lock") if isinstance(raw.get("game_lock"), dict) else {}
    process_rules_raw = (
        raw.get("process_rules") if isinstance(raw.get("process_rules"), dict) else {}
    )
    gui_raw = raw.get("gui") if isinstance(raw.get("gui"), dict) else {}
    engines_raw = raw.get("engines") if isinstance(raw.get("engines"), dict) else {}
    engines_enabled = _as_bool(engines_raw.get("enabled"), False)
    updates_raw = raw.get("updates") if isinstance(raw.get("updates"), dict) else {}

    def _str_list(value: Any, default: tuple[str, ...]) -> tuple[str, ...]:
        if isinstance(value, (list, tuple)):
            items = [str(item).strip() for item in value if str(item).strip()]
            if items:
                return tuple(items)
        return default

    def _as_float(value: Any, default: float, *, minimum: float | None = None) -> float:
        try:
            result = float(value)  # type: ignore[arg-type]
        except Exception:
            result = float(default)
        if minimum is not None:
            result = max(minimum, result)
        return result

    def _process_rules(value: Any) -> tuple[ProcessRule, ...]:
        # [[process_rules.rules]] — массив таблиц; не-dict записи и записи без
        # pattern пропускаются (правило без паттерна бессмысленно).
        if not isinstance(value, (list, tuple)):
            return ()
        rules: list[ProcessRule] = []
        for item in value:
            if not isinstance(item, dict):
                continue
            pattern = _as_str(item.get("pattern"), "")
            if not pattern:
                continue
            name = _as_str(item.get("name"), "") or pattern
            rules.append(
                ProcessRule(name=name, pattern=pattern, enabled=_as_bool(item.get("enabled"), True))
            )
        return tuple(rules)

    def _process_policies(value: Any) -> dict[str, str]:
        # [process_rules.policies] — плоская таблица {имя процесса: политика}.
        # Сырые строки: форму значения проверяет core/pid_rules (на записи через
        # API — строго, при чтении файла — терпимо, с логом на битую запись).
        if not isinstance(value, dict):
            return {}
        policies: dict[str, str] = {}
        for raw_name, raw_value in value.items():
            name = _as_str(raw_name, "").strip()
            if not name or isinstance(raw_value, (dict, list, tuple)):
                continue
            policies[name] = _as_str(raw_value, "").strip()
        return policies

    cfg = AppConfig(
        zapret_root=str(resolve_zapret_root(
            _as_str(raw.get("zapret_root"), DEFAULT_ZAPRET_ROOT), file_path.absolute().parent
        )),
        host=_as_str(raw.get("host"), DEFAULT_HOST),
        port=_as_int(raw.get("port"), DEFAULT_PORT, minimum=1, maximum=65535),
        discord_restart_enabled=_as_bool(raw.get("discord_restart_enabled"), True),
        auto_restart_engine_on_exit=_as_bool(raw.get("auto_restart_engine_on_exit"), False),
        probes_enabled=_as_bool(probes_raw.get("enabled"), True),
        probes_interval_sec=_as_int(probes_raw.get("interval_sec"), 30, minimum=5, maximum=3600),
        probes_concurrency=_as_int(probes_raw.get("concurrency"), 24, minimum=1, maximum=128),
        probes_timeout_sec=_as_int(probes_raw.get("timeout_sec"), 5, minimum=1, maximum=60),
        probes_max_targets=_as_int(probes_raw.get("max_targets"), 40, minimum=1, maximum=500),
        probes_baseline_port_min=_as_int(
            probes_raw.get("baseline_local_port_min"), 41000, minimum=1024, maximum=65535
        ),
        probes_baseline_port_max=_as_int(
            probes_raw.get("baseline_local_port_max"), 41015, minimum=1024, maximum=65535
        ),
        probes_doh_endpoints=_str_list(
            probes_raw.get("doh_endpoints"),
            ("https://cloudflare-dns.com/dns-query", "https://dns.google/dns-query"),
        ),
        probes_public_ip_endpoints=_str_list(
            probes_raw.get("public_ip_endpoints"),
            ("https://checkip.amazonaws.com", "https://api.ipify.org"),
        ),
        probes_learning_enabled=_as_bool(learning_raw.get("enabled"), True),
        probes_learning_trigger_fails=_as_int(
            learning_raw.get("trigger_fails"), 3, minimum=1, maximum=1000
        ),
        probes_learning_window_sec=_as_int(
            learning_raw.get("window_sec"), 120, minimum=5, maximum=86400
        ),
        probes_learning_pacing_sec=_as_float(
            learning_raw.get("pacing_sec"), 1.5, minimum=0.05
        ),
        probes_learning_max_attempts=_as_int(
            learning_raw.get("max_attempts"), 40, minimum=1, maximum=1000
        ),
        probes_learning_cooldown_sec=_as_int(
            learning_raw.get("cooldown_sec"), 900, minimum=0, maximum=86400
        ),
        probes_learning_max_parallel_hosts=_as_int(
            learning_raw.get("max_parallel_hosts"), 2, minimum=1, maximum=16
        ),
        probes_learning_hourly_budget=_as_int(
            learning_raw.get("hourly_budget"), 30, minimum=1, maximum=10000
        ),
        probes_learning_exclude=_str_list(
            learning_raw.get("exclude"), DEFAULT_LEARN_PROBE_EXCLUDE
        ),
        probes_learning_exclude_file=_as_str(learning_raw.get("exclude_file"), ""),
        priors_enabled=_as_bool(priors_raw.get("enabled"), True),
        priors_park_after_fails=_as_int(priors_raw.get("park_after_fails"), 12, minimum=1, maximum=10000),
        priors_park_hours=_as_float(priors_raw.get("park_hours"), 6.0, minimum=0.0),
        priors_beta=_as_float(priors_raw.get("beta_prior"), 2.0, minimum=0.0),
        lock_fails_tcp=_as_int(locks_raw.get("lock_fails_tcp"), 3, minimum=1, maximum=10000),
        lock_fails_udp=_as_int(locks_raw.get("lock_fails_udp"), 1, minimum=1, maximum=10000),
        direct_ok_remove_fails=_as_int(direct_ok_raw.get("remove_fails"), 3, minimum=1, maximum=1000),
        direct_ok_readd_cooldown_sec=_as_int(
            direct_ok_raw.get("readd_cooldown_sec"), 600, minimum=0, maximum=86400
        ),
        direct_ok_apply_min_interval_sec=_as_int(
            direct_ok_raw.get("apply_min_interval_sec"), 300, minimum=0, maximum=86400
        ),
        direct_ok_fallback_fail_streak=_as_int(
            direct_ok_raw.get("fallback_fail_streak"), 12, minimum=1, maximum=1000
        ),
        direct_ok_fallback_after_sec=_as_int(
            direct_ok_raw.get("fallback_after_sec"), 60, minimum=0, maximum=86400
        ),
        direct_ok_fallback_hold_sec=_as_int(
            direct_ok_raw.get("fallback_hold_sec"), 1800, minimum=1, maximum=86400
        ),
        dns_enabled=_as_bool(dns_raw.get("enabled"), True),
        dns_mode=_as_dns_mode(dns_raw.get("mode")),
        dns_interval_sec=_as_int(dns_raw.get("interval_sec"), 60, minimum=10, maximum=86400),
        dns_pin_hosts=_str_list(dns_raw.get("pin_hosts"), ()),
        dns_pin_mismatched=_as_bool(dns_raw.get("pin_mismatched"), False),
        pass_first_enabled=pass_first_raw.get("enabled") is True,
        direct_first_groups=_group_names(direct_first_raw.get("groups")),
        direct_first_period_sec=_as_int(
            direct_first_raw.get("period_sec"), 600, minimum=1, maximum=86400
        ),
        direct_first_proto=_proto_tokens(direct_first_raw.get("proto")),
        game_processes=_game_processes(game_raw.get("processes")),
        game_ports=_port_tokens(game_raw.get("ports")),
        game_exclude_ports=_port_tokens_explicit(game_raw.get("exclude_ports"), ("443", "80")),
        game_lock_enabled=_as_bool(game_lock_raw.get("enabled"), False),
        game_lock_unlock_fails=_as_int(
            game_lock_raw.get("unlock_fails"), 3, minimum=1, maximum=1000
        ),
        process_rules_enabled=_as_bool(process_rules_raw.get("enabled"), True),
        process_rules_interval_sec=_as_float(
            process_rules_raw.get("interval_sec"), 2.0, minimum=0.5
        ),
        process_rules_rules=_process_rules(process_rules_raw.get("rules")),
        process_rules_policies=_process_policies(process_rules_raw.get("policies")),
        gui_enabled=_as_bool(gui_raw.get("enabled"), True),
        gui_shell=_as_gui_shell(gui_raw.get("shell")),
        shell_exe=_as_str(gui_raw.get("shell_exe"), ""),
        engines_enabled=engines_enabled,
        engine_instances=_engine_instances(engines_raw.get("instances"), engines_enabled),
        update_repository=_as_str(updates_raw.get("repository"), DEFAULT_UPDATE_REPOSITORY),
    )
    if cfg.probes_baseline_port_max < cfg.probes_baseline_port_min:
        object.__setattr__(cfg, "probes_baseline_port_max", cfg.probes_baseline_port_min)
    return cfg


_CONFIG_LOCK_PLACEHOLDER: Any = None  # явная точка расширения под будущий кэш

_CACHED_CONFIG: AppConfig | None = None


def get_config() -> AppConfig:
    """Кэшированный config AppConfig (после activate не меняется)."""
    global _CACHED_CONFIG
    if _CACHED_CONFIG is None:
        _CACHED_CONFIG = load_config()
    return _CACHED_CONFIG


def reload_config() -> AppConfig:
    """Перечитывает config.toml и обновляет кэш get_config()."""
    global _CACHED_CONFIG
    _CACHED_CONFIG = load_config()
    return _CACHED_CONFIG


__all__ = [
    "AppConfig",
    "CONFIG_FILE_NAME",
    "DATA_DIR_NAME",
    "DEFAULT_ENGINE_INSTANCES",
    "DEFAULT_HOST",
    "DEFAULT_LEARN_PROBE_EXCLUDE",
    "DEFAULT_PORT",
    "DEFAULT_ZAPRET_ROOT",
    "EngineInstanceConfig",
    "ProcessRule",
    "PROJECT_ROOT_ENV",
    "config_path",
    "data_dir",
    "get_config",
    "load_config",
    "project_root",
    "reload_config",
]
