"""Собственное SQLite-хранилище оркестратора (замена settings/store из zapretgui).

База: ``data/orch.sqlite``; единственная секция ``orchestra`` хранится таблицей
``sections(name TEXT PRIMARY KEY, value TEXT)`` где value — JSON раздела
в формате ``default_orchestra()`` из zapretgui
(``settings/whitelist/locked/user_locked/user_blocked/history``; 9 askey:
tls, http, quic, discord, wireguard, mtproto, dns, stun, unknown).

Семантика всех ``*_orchestra_*`` функций (41 шт.) перенесена из
``zapretgui-src/src/settings/store.py`` as-is: сигнатуры, дефолты и правила
нормализации ключей совпадают, формат раздела совместим с zapretgui.
Отличие от донора — потокобезопасность одна и та же (RLock), но база наша,
без пресетов/мета-таблиц, и ревизия не нужна (процесс в хранилище один).
"""

from __future__ import annotations

import copy
import json
import re
import sqlite3
import time
from pathlib import Path
from threading import RLock
from typing import Any, Callable

from orch.infra import config as _config

# ─────────────────────────────────────────────────────────────────────────
# Константы формата (синхронизировано с settings/schema.py донора)
# ─────────────────────────────────────────────────────────────────────────

SECTION_ORCHESTRA = "orchestra"
SECTION_LEARNING_ORDER = "learning_order"
SECTION_LEARNING_STATS = "learning_order_stats"
SECTION_LEARNING_RTT = "learning_rtt_stats"
_RTT_SHA = re.compile("[0-9a-f]{64}")
_RTT_SAMPLES = 31
_RTT_PER_STRATEGY = 32
_RTT_BUCKETS = 2048
# Произвольные JSON-секции приложения (не входят в формат донора, наш документ расширен)
SECTION_PRIORS = "priors"            # {"network_profile": str, "groups": {...}}
SECTION_PARKED = "parked"            # {target: {"askey", "fails", "until", "parked_at"}}
SECTION_PROBE_RESULTS = "probe_results"  # ring-list последних результатов проб
SECTION_DIRECT_OK = "direct_ok"      # {target: {"askey": str, "ts": epoch}} — direct (без обхода) работает
SECTION_STRATEGY_CATALOG = "strategy_catalog"  # [{"key", "catalog", "name", ...}] — каталог стратегий из установки
DATABASE_FILE_NAME = "orch.sqlite"

ORCHESTRA_ASKEYS = (
    "tls",
    "http",
    "quic",
    "discord",
    "wireguard",
    "mtproto",
    "dns",
    "stun",
    "unknown",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sections (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Наблюдаемые процессы (docs/process-attribution.md §4): заполняется по событиям
-- «процесс name с pid X замечен», читается страницей «Процессы» (GET API).
CREATE TABLE IF NOT EXISTS process_observations (
    name TEXT PRIMARY KEY,
    last_pid INTEGER NOT NULL DEFAULT 0,
    connections INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL DEFAULT '',
    last_seen TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_process_observations_last_seen
    ON process_observations(last_seen);
"""

_LOCK = RLock()
_CONNECTION: sqlite3.Connection | None = None
_CONNECTION_PATH: Path | None = None
_CACHE: dict[str, Any] | None = None  # нормализованный документ {"orchestra": {...}}
# Переопределение пути базы (тесты/импорт); None — канонический data/orch.sqlite.
_DATABASE_PATH_OVERRIDE: Path | None = None


# ─────────────────────────────────────────────────────────────────────────
# Нормализация (перенос из settings/normalize.py донора)
# ─────────────────────────────────────────────────────────────────────────

def _as_dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_str(value: object, default: str = "") -> str:
    if value is None:
        return str(default or "")
    return str(value)


def _as_clean_str(value: object, default: str = "") -> str:
    return _as_str(value, default).strip()


def _as_bool(value: object, default: bool) -> bool:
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


def _as_int(value: object, default: int, *, minimum: int | None = None, maximum: int | None = None) -> int:
    try:
        result = int(value)  # type: ignore[arg-type]
    except Exception:
        result = int(default)
    if minimum is not None:
        result = max(minimum, result)
    if maximum is not None:
        result = min(maximum, result)
    return result


def _unique_str_list(value: object) -> list[str]:
    if not isinstance(value, (list, tuple, set)):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = _as_clean_str(item)
        if not text:
            continue
        normalized = text.lower()
        if normalized in seen:
            continue
        seen.add(normalized)
        result.append(text)
    return result


def _unique_int_list(value: object) -> list[int]:
    if not isinstance(value, (list, tuple, set)):
        return []
    result: list[int] = []
    seen: set[int] = set()
    for item in value:
        try:
            number = int(item)  # type: ignore[arg-type]
        except Exception:
            continue
        if number in seen:
            continue
        seen.add(number)
        result.append(number)
    return result


def _normalize_lookup_key(value: object) -> str:
    return _as_clean_str(value).lower()


def _normalize_askey(value: object) -> str:
    normalized = _as_clean_str(value).lower()
    return normalized if normalized in ORCHESTRA_ASKEYS else "tls"


# ─────────────────────────────────────────────────────────────────────────
# Дефолты раздела orchestra (перенос из settings/schema.py донора)
# ─────────────────────────────────────────────────────────────────────────

def default_orchestra_settings() -> dict[str, Any]:
    return {
        "strict_detection": True,
        "keep_debug_file": False,
        "auto_restart_on_discord_fail": True,
        "discord_fails_for_restart": 3,
        "lock_successes": 3,
        "unlock_fails": 3,
    }


def default_orchestra_locked_maps() -> dict[str, dict[str, int]]:
    return {askey: {} for askey in ORCHESTRA_ASKEYS}


def default_orchestra_user_locked_maps() -> dict[str, list[str]]:
    return {askey: [] for askey in ORCHESTRA_ASKEYS}


def default_orchestra_user_blocked_maps() -> dict[str, dict[str, list[int]]]:
    return {askey: {} for askey in ORCHESTRA_ASKEYS}


def default_orchestra() -> dict[str, Any]:
    """Канонический формат раздела orchestra (совместим с zapretgui)."""
    return {
        "settings": default_orchestra_settings(),
        "whitelist": {"user_domains": []},
        "locked": default_orchestra_locked_maps(),
        "user_locked": default_orchestra_user_locked_maps(),
        "user_blocked": default_orchestra_user_blocked_maps(),
        "history": {},
    }


# ─────────────────────────────────────────────────────────────────────────
# Нормализация раздела orchestra (перенос normalize_orchestra* донора)
# ─────────────────────────────────────────────────────────────────────────

def _normalize_orchestra_settings(data: object) -> dict[str, Any]:
    raw = _as_dict(data)
    defaults = default_orchestra_settings()
    return {
        "strict_detection": _as_bool(raw.get("strict_detection"), defaults["strict_detection"]),
        "keep_debug_file": _as_bool(raw.get("keep_debug_file"), defaults["keep_debug_file"]),
        "auto_restart_on_discord_fail": _as_bool(
            raw.get("auto_restart_on_discord_fail"),
            defaults["auto_restart_on_discord_fail"],
        ),
        "discord_fails_for_restart": _as_int(
            raw.get("discord_fails_for_restart"),
            defaults["discord_fails_for_restart"],
            minimum=0,
        ),
        "lock_successes": _as_int(raw.get("lock_successes"), defaults["lock_successes"], minimum=0),
        "unlock_fails": _as_int(raw.get("unlock_fails"), defaults["unlock_fails"], minimum=0),
    }


def _normalize_orchestra_locked_maps(data: object) -> dict[str, dict[str, int]]:
    raw = _as_dict(data)
    # ключи источника могут прийти в произвольном регистре ("TLS", "Quic") —
    # приводим к каноничным askey ДО чтения, иначе данные молча теряются
    raw_lower: dict[str, dict[str, Any]] = {}
    for raw_key, raw_value in raw.items():
        canonical = _normalize_askey(raw_key)
        source = _as_dict(raw_value)
        bucket = raw_lower.setdefault(canonical, {})
        for lookup_key, strategy in source.items():
            target = _normalize_lookup_key(lookup_key)
            if not target:
                continue
            bucket[target] = _as_int(strategy, 0, minimum=0)
    normalized: dict[str, dict[str, int]] = {}
    for askey in ORCHESTRA_ASKEYS:
        normalized[askey] = dict(raw_lower.get(askey, {}))
    return normalized


def _normalize_orchestra_user_locked_maps(data: object) -> dict[str, list[str]]:
    raw = _as_dict(data)
    # тот же фикс регистра, что у locked: неканоничные ключи ("STUN") не теряются,
    # а мерджатся в каноничный askey
    raw_lower: dict[str, list[str]] = {}
    for raw_key, raw_values in raw.items():
        canonical = _normalize_askey(raw_key)
        bucket = raw_lower.setdefault(canonical, [])
        for item in _unique_str_list(raw_values):
            target = _normalize_lookup_key(item)
            if target and target not in bucket:
                bucket.append(target)
    normalized: dict[str, list[str]] = {}
    for askey in ORCHESTRA_ASKEYS:
        normalized[askey] = list(raw_lower.get(askey, []))
    return normalized


def _normalize_orchestra_user_blocked_maps(data: object) -> dict[str, dict[str, list[int]]]:
    raw = _as_dict(data)
    raw_lower: dict[str, dict[str, list[int]]] = {}
    for raw_key, raw_source in raw.items():
        canonical = _normalize_askey(raw_key)
        bucket = raw_lower.setdefault(canonical, {})
        for lookup_key, strategies in _as_dict(raw_source).items():
            target = _normalize_lookup_key(lookup_key)
            if not target:
                continue
            bucket[target] = _unique_int_list(strategies)
    normalized: dict[str, dict[str, list[int]]] = {}
    for askey in ORCHESTRA_ASKEYS:
        normalized[askey] = dict(raw_lower.get(askey, {}))
    return normalized


def _normalize_orchestra_history(data: object) -> dict[str, Any]:
    raw = _as_dict(data)
    normalized: dict[str, dict[str, dict[str, int]]] = {}
    for lookup_key, strategies in raw.items():
        target = _normalize_lookup_key(lookup_key)
        if not target:
            continue
        strategies_raw = _as_dict(strategies)
        strategies_out: dict[str, dict[str, int]] = {}
        for strategy_key, metrics in strategies_raw.items():
            strategy_name = _as_clean_str(strategy_key)
            if not strategy_name:
                continue
            metrics_raw = _as_dict(metrics)
            strategies_out[strategy_name] = {
                "successes": _as_int(metrics_raw.get("successes"), 0, minimum=0),
                "failures": _as_int(metrics_raw.get("failures"), 0, minimum=0),
            }
        normalized[target] = strategies_out
    return normalized


def normalize_orchestra(data: object) -> dict[str, Any]:
    """Каноническая нормализация всего раздела orchestra (как в zapretgui)."""
    raw = _as_dict(data)
    whitelist_raw = _as_dict(raw.get("whitelist"))
    return {
        "settings": _normalize_orchestra_settings(raw.get("settings")),
        "whitelist": {
            "user_domains": [
                item
                for item in (_normalize_lookup_key(v) for v in _unique_str_list(whitelist_raw.get("user_domains")))
                if item
            ],
        },
        "locked": _normalize_orchestra_locked_maps(raw.get("locked")),
        "user_locked": _normalize_orchestra_user_locked_maps(raw.get("user_locked")),
        "user_blocked": _normalize_orchestra_user_blocked_maps(raw.get("user_blocked")),
        "history": _normalize_orchestra_history(raw.get("history")),
    }


def _serialize_section(value: Any) -> str:
    # Байт-в-байт как _serialize_section донора: компактный JSON, sort_keys.
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


# ─────────────────────────────────────────────────────────────────────────
# Соединение с нашей базой (data/orch.sqlite)
# ─────────────────────────────────────────────────────────────────────────

def set_database_path(path: str | Path | None) -> None:
    """Перенацеливает хранилище на другую базу (тесты); None — канонический путь."""
    global _DATABASE_PATH_OVERRIDE
    with _LOCK:
        _DATABASE_PATH_OVERRIDE = Path(path) if path is not None else None
        _close_connection_locked()


def get_database_path() -> Path:
    if _DATABASE_PATH_OVERRIDE is not None:
        return _DATABASE_PATH_OVERRIDE
    return _config.data_dir() / DATABASE_FILE_NAME


def close_database() -> None:
    """Закрывает базу (переоткроется лениво при следующем обращении)."""
    with _LOCK:
        _close_connection_locked()


def _close_connection_locked() -> None:
    global _CONNECTION, _CONNECTION_PATH, _CACHE
    connection = _CONNECTION
    _CONNECTION = None
    _CONNECTION_PATH = None
    _CACHE = None
    if connection is not None:
        try:
            connection.close()
        except sqlite3.Error:
            pass


def _backup_corrupt_database_locked(path: Path, error: Exception) -> None:
    timestamp = time.time_ns()
    for suffix in ("", "-wal", "-shm"):
        source = Path(str(path) + suffix)
        if not source.exists():
            continue
        target = path.with_name(f"{path.name}.corrupt.{timestamp}{suffix}.bak")
        try:
            source.replace(target)
        except OSError:
            pass
    from orch.infra.logger import log

    log(f"orch.sqlite повреждена ({error}); создана новая база", "ERROR")


def _is_corruption_error(error: Exception) -> bool:
    if isinstance(error, json.JSONDecodeError):
        return True
    message = str(error).lower()
    return any(
        marker in message
        for marker in (
            "file is not a database",
            "database disk image is malformed",
            "database malformed",
            "malformed json",
        )
    )


def _open_connection(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            path,
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA busy_timeout=10000")
        connection.executescript(_SCHEMA)
        return connection
    except Exception:
        if connection is not None:
            connection.close()
        raise


def _get_connection_locked() -> sqlite3.Connection:
    global _CONNECTION, _CONNECTION_PATH, _CACHE
    path = get_database_path().resolve()
    if _CONNECTION is not None and _CONNECTION_PATH == path:
        return _CONNECTION
    _close_connection_locked()
    connection: sqlite3.Connection | None = None
    try:
        connection = _open_connection(path)
    except Exception as error:
        if not _is_corruption_error(error):
            raise
        _backup_corrupt_database_locked(path, error)
        connection = _open_connection(path)
    _CONNECTION = connection
    _CONNECTION_PATH = path
    return connection


def _read_orchestra_from_db_locked(connection: sqlite3.Connection) -> dict[str, Any]:
    """Читает и нормализует раздел orchestra прямо из базы (без кэша)."""
    try:
        row = connection.execute(
            "SELECT value FROM sections WHERE name=?", (SECTION_ORCHESTRA,)
        ).fetchone()
    except sqlite3.OperationalError:
        row = None  # таблица ещё не создана (первый write создаст)
    if row is None:
        return default_orchestra()
    payload = str(row[0])
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        # Битая секция не должна ронять приложение: считаем раздел пустым.
        from orch.infra.logger import log

        log(f"Раздел {SECTION_ORCHESTRA!r} повреждён и прочитан как пустой", "ERROR")
        return default_orchestra()
    return normalize_orchestra(data)


def _read_document_locked() -> dict[str, Any]:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    connection = _get_connection_locked()
    _CACHE = {"orchestra": _read_orchestra_from_db_locked(connection)}
    return _CACHE


def _write_orchestra_locked(connection: sqlite3.Connection, orchestra: dict[str, Any]) -> None:
    connection.execute(
        """
        INSERT INTO sections(name, value) VALUES(?, ?)
        ON CONFLICT(name) DO UPDATE SET value=excluded.value
        """,
        (SECTION_ORCHESTRA, _serialize_section(orchestra)),
    )


# ─────────────────────────────────────────────────────────────────────────
# Произвольные JSON-секции документа (priors/parked/probe_results и т.п.)
# ─────────────────────────────────────────────────────────────────────────

def _read_json_section_locked(connection: sqlite3.Connection, name: str, default: Any) -> Any:
    try:
        row = connection.execute(
            "SELECT value FROM sections WHERE name=?", (name,)
        ).fetchone()
    except sqlite3.OperationalError:
        return copy.deepcopy(default)
    if row is None:
        return copy.deepcopy(default)
    try:
        return json.loads(str(row[0]))
    except json.JSONDecodeError:
        from orch.infra.logger import log

        log(f"Раздел {name!r} повреждён и прочитан как пустой", "ERROR")
        return copy.deepcopy(default)


def _write_json_section_locked(connection: sqlite3.Connection, name: str, value: Any) -> None:
    connection.execute(
        """
        INSERT INTO sections(name, value) VALUES(?, ?)
        ON CONFLICT(name) DO UPDATE SET value=excluded.value
        """,
        (name, _serialize_section(value)),
    )


def get_json_section(name: str, default: Any = None) -> Any:
    """Читает произвольную JSON-секцию документа (deepcopy)."""
    with _LOCK:
        connection = _get_connection_locked()
        value = _read_json_section_locked(connection, name, default)
        if isinstance(value, (dict, list)):
            return copy.deepcopy(value)
        return value


def set_json_section(name: str, value: Any) -> bool:
    """Пишет произвольную JSON-секцию документа в своей транзакции."""
    with _LOCK:
        connection = _get_connection_locked()
        connection.execute("BEGIN IMMEDIATE")
        try:
            _write_json_section_locked(connection, name, value)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
    return True


def _rtt_hash(value: object) -> bool:
    return isinstance(value, str) and _RTT_SHA.fullmatch(value) is not None


def _rtt_ms(value: object) -> bool:
    return type(value) in (int, float) and 0 < value <= 60_000


def learning_rtt_buckets(doc: object) -> dict:
    """Validate optional evidence, never trusting a target name as a bucket."""
    data = _as_dict(doc)
    if type(data.get("version")) is not int or data["version"] != 1:
        return {}
    clean = {}
    size = 0
    for family, strategies in _as_dict(data.get("buckets")).items():
        if family not in ORCHESTRA_ASKEYS:
            continue
        for digest, buckets in _as_dict(strategies).items():
            if not _rtt_hash(digest) or not isinstance(buckets, dict):
                continue
            if len(buckets) > _RTT_PER_STRATEGY:
                continue
            for key, samples in buckets.items():
                if not _rtt_hash(key) or not isinstance(samples, list):
                    continue
                valid = [ms for ms in samples[-_RTT_SAMPLES:] if _rtt_ms(ms)]
                if valid:
                    size += 1
                    if size > _RTT_BUCKETS:
                        return {}
                    clean.setdefault(family, {}).setdefault(digest, {})[key] = valid
    return clean


def get_learning_rtt() -> dict:
    """Keep SQL failures visible to the enclosing reset/write transaction."""
    with _LOCK:
        db = _get_connection_locked()
        row = db.execute("SELECT value FROM sections WHERE name=?", (SECTION_LEARNING_RTT,)).fetchone()
        if not row:
            return {"version": 1, "buckets": {}}
        try:
            return _as_dict(json.loads(row[0]))
        except (ValueError, RecursionError):
            return {}


def record_learning_rtt(family: str, fingerprint: str, bucket_hash: str, ms: float) -> bool:
    """Append one independent observation. At capacity, only update known buckets."""
    if (family not in ORCHESTRA_ASKEYS or not _rtt_hash(fingerprint)
            or not _rtt_hash(bucket_hash) or not _rtt_ms(ms)):
        return False
    with _LOCK:
        db = _get_connection_locked()
        db.execute("BEGIN IMMEDIATE")
        try:
            doc = get_learning_rtt()
            if type(doc.get("version")) is not int or doc["version"] != 1:
                db.rollback()
                return False
            buckets = learning_rtt_buckets(doc)
            targets = buckets.setdefault(family, {}).setdefault(fingerprint, {})
            if bucket_hash not in targets and (
                len(targets) >= _RTT_PER_STRATEGY
                or sum(len(group) for strategies in buckets.values() for group in strategies.values()) >= _RTT_BUCKETS
            ):
                db.rollback()
                return False
            targets[bucket_hash] = [*targets.get(bucket_hash, []), ms][-_RTT_SAMPLES:]
            _write_json_section_locked(db, SECTION_LEARNING_RTT, {"version": 1, "buckets": buckets})
            db.commit()
        except Exception:
            db.rollback()
            raise
    return True


def reset_orchestra_learning(
    recalculate: Callable[[dict, dict], dict | None] | None = None,
) -> bool:
    """Finish one learning cycle atomically; return whether an order was computed.

    Read the raw document strictly: the forgiving getters may silently replace a
    damaged section with defaults. Reset must never rewrite unrelated fields.
    The callback receives the final fingerprint counts and previous order.
    """
    global _CACHE
    with _LOCK:
        connection = _get_connection_locked()

        def read(name: str) -> dict:
            row = connection.execute("SELECT value FROM sections WHERE name=?", (name,)).fetchone()
            doc = {} if row is None else json.loads(row[0])
            if not isinstance(doc, dict):
                raise ValueError(f"Некорректная секция {name}")
            return doc

        connection.execute("BEGIN IMMEDIATE")
        try:
            current = read(SECTION_ORCHESTRA)
            stats = read(SECTION_LEARNING_STATS)
            recalculated = False
            if stats and (stats.get("version") != 1 or not isinstance(stats.get("counts"), dict)):
                raise ValueError("Неподдерживаемый формат статистики обучения")
            if recalculate is not None and stats.get("counts"):
                before = read(SECTION_LEARNING_ORDER)
                if before and (before.get("version") != 1 or not isinstance(before.get("orders"), dict)):
                    raise ValueError("Неподдерживаемый формат порядка стратегий")
                after = recalculate(stats["counts"], before)
                if after:
                    if after != before:
                        _write_json_section_locked(connection, SECTION_LEARNING_ORDER, after)
                    recalculated = True
            current.update(
                locked=default_orchestra_locked_maps(),
                user_locked=default_orchestra_user_locked_maps(),
                history={},
            )
            _write_orchestra_locked(connection, current)
            connection.execute(
                "DELETE FROM sections WHERE name IN (?, ?)", (SECTION_LEARNING_STATS, SECTION_LEARNING_RTT)
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        _CACHE = None
        return recalculated


# ─────────────────────────────────────────────────────────────────────────
# Каталог стратегий (секция strategy_catalog; импорт из установки zapretgui)
# ─────────────────────────────────────────────────────────────────────────

# Поля записи каталога: строковые текстовые (нормализуются в str) и типизированные.
_STRATEGY_CATALOG_STR_FIELDS = ("old_name", "label", "author", "description", "target_askey")
_STRATEGY_CATALOG_KNOWN_FIELDS = frozenset(
    {
        "key",
        "catalog",
        "name",
        "old_name",
        "label",
        "author",
        "description",
        "args",
        "target_askey",
        "enabled",
        "imported_ts",
        "blob_refs",
    }
)


def _normalize_strategy_catalog_entry(raw: object) -> dict[str, Any] | None:
    """Нормализует одну запись каталога; без key или args — None (выброшена)."""
    entry = _as_dict(raw)
    key = _as_clean_str(entry.get("key"))
    args = _as_str(entry.get("args"))
    if not key or not args.strip():
        return None
    normalized: dict[str, Any] = {
        "key": key,
        "catalog": _as_clean_str(entry.get("catalog")),
        "name": _as_str(entry.get("name")),
        "args": args,
        "enabled": _as_bool(entry.get("enabled"), False),
        "imported_ts": _as_int(entry.get("imported_ts"), 0, minimum=0),
        "blob_refs": _unique_str_list(entry.get("blob_refs")),
    }
    for field in _STRATEGY_CATALOG_STR_FIELDS:
        normalized[field] = _as_str(entry.get(field))
    for field in entry:
        if field not in _STRATEGY_CATALOG_KNOWN_FIELDS:
            normalized[_as_str(field)] = _as_str(entry.get(field))
    return normalized


def get_strategy_catalog() -> list[dict]:
    """Каталог стратегий из секции strategy_catalog; пусто/битая — []."""
    data = get_json_section(SECTION_STRATEGY_CATALOG, [])
    return data if isinstance(data, list) else []


def set_strategy_catalog(entries: list[dict]) -> None:
    """Записывает каталог стратегий в секцию strategy_catalog (полная перезапись)."""
    normalized = [
        entry
        for entry in (_normalize_strategy_catalog_entry(raw) for raw in (entries or []))
        if entry is not None
    ]
    set_json_section(SECTION_STRATEGY_CATALOG, normalized)


# ─────────────────────────────────────────────────────────────────────────
# Путь-хелперы и read-modify-write (семантика _update_settings донора)
# ─────────────────────────────────────────────────────────────────────────

def _get_path_value(data: dict[str, Any], path: tuple[str, ...], default: Any = None) -> Any:
    current: Any = data
    for part in path:
        if not isinstance(current, dict) or part not in current:
            return default
        current = current[part]
    return current


def _set_path_value(data: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    current = data
    for part in path[:-1]:
        if not isinstance(current.get(part), dict):
            current[part] = {}
        current = current[part]
    current[path[-1]] = value


def _read_path_value(path: tuple[str, ...], default: Any = None) -> Any:
    with _LOCK:
        value = _get_path_value(_read_document_locked(), path, default)
        if isinstance(value, (dict, list)):
            return copy.deepcopy(value)
        return value


def _update_settings(mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    global _CACHE
    with _LOCK:
        connection = _get_connection_locked()
        connection.execute("BEGIN IMMEDIATE")
        try:
            # Перечитываем базу внутри write-транзакции — защита read-modify-write.
            current = _read_orchestra_from_db_locked(connection)
            # Мутаторы работают с документом {"orchestra": {...}} как в доноре.
            working = {"orchestra": copy.deepcopy(current)}
            mutator(working)
            normalized = normalize_orchestra(working["orchestra"])
            if normalized == current:
                connection.rollback()
            else:
                _write_orchestra_locked(connection, normalized)
                connection.commit()
        except Exception:
            connection.rollback()
            raise
        _CACHE = {"orchestra": copy.deepcopy(normalized)}
        return copy.deepcopy(_CACHE)


def _get_bool(path: tuple[str, ...], default: bool = False) -> bool:
    return bool(_read_path_value(path, default))


def _set_bool(path: tuple[str, ...], value: bool) -> bool:
    _update_settings(lambda data: _set_path_value(data, path, bool(value)))
    return True


def _get_int(path: tuple[str, ...], default: int = 0) -> int:
    return int(_read_path_value(path, default))


def _set_int(path: tuple[str, ...], value: int) -> bool:
    _update_settings(lambda data: _set_path_value(data, path, int(value)))
    return True


# ─────────────────────────────────────────────────────────────────────────
# Публичный API: 41 функция *_orchestra_* (строки 1179–2119 store.py донора)
# ─────────────────────────────────────────────────────────────────────────

def get_orchestra_settings() -> dict[str, Any]:
    return _read_path_value(("orchestra", "settings"), None) or {}


def set_orchestra_settings(values: dict[str, Any]) -> dict[str, Any]:
    updated = _update_settings(lambda data: data["orchestra"]["settings"].update(_as_dict(values)))
    return copy.deepcopy(updated["orchestra"]["settings"])


def get_orchestra_strict_detection() -> bool:
    return _get_bool(("orchestra", "settings", "strict_detection"), True)


def set_orchestra_strict_detection(value: bool) -> bool:
    return _set_bool(("orchestra", "settings", "strict_detection"), value)


def get_orchestra_keep_debug_file() -> bool:
    return _get_bool(("orchestra", "settings", "keep_debug_file"), False)


def set_orchestra_keep_debug_file(value: bool) -> bool:
    return _set_bool(("orchestra", "settings", "keep_debug_file"), value)


def get_orchestra_auto_restart_on_discord_fail() -> bool:
    return _get_bool(("orchestra", "settings", "auto_restart_on_discord_fail"), True)


def set_orchestra_auto_restart_on_discord_fail(value: bool) -> bool:
    return _set_bool(("orchestra", "settings", "auto_restart_on_discord_fail"), value)


def get_orchestra_discord_fails_for_restart() -> int:
    return _get_int(("orchestra", "settings", "discord_fails_for_restart"), 3)


def set_orchestra_discord_fails_for_restart(value: int) -> bool:
    return _set_int(("orchestra", "settings", "discord_fails_for_restart"), value)


def get_orchestra_lock_successes() -> int:
    return _get_int(("orchestra", "settings", "lock_successes"), 3)


def set_orchestra_lock_successes(value: int) -> bool:
    return _set_int(("orchestra", "settings", "lock_successes"), value)


def get_orchestra_unlock_fails() -> int:
    return _get_int(("orchestra", "settings", "unlock_fails"), 3)


def set_orchestra_unlock_fails(value: int) -> bool:
    return _set_int(("orchestra", "settings", "unlock_fails"), value)


def get_orchestra_whitelist_user_domains() -> list[str]:
    values = _read_path_value(("orchestra", "whitelist", "user_domains"), [])
    return _unique_str_list(values)


def set_orchestra_whitelist_user_domains(domains: list[str]) -> bool:
    normalized = [_normalize_lookup_key(item) for item in _unique_str_list(domains) if _normalize_lookup_key(item)]
    _update_settings(lambda data: _set_path_value(data, ("orchestra", "whitelist", "user_domains"), normalized))
    return True


def add_orchestra_whitelist_domain(domain: str) -> bool:
    items = get_orchestra_whitelist_user_domains()
    value = _normalize_lookup_key(domain)
    if value and value not in items:
        items.append(value)
    return set_orchestra_whitelist_user_domains(items)


def remove_orchestra_whitelist_domain(domain: str) -> bool:
    value = _normalize_lookup_key(domain)
    items = [item for item in get_orchestra_whitelist_user_domains() if item != value]
    return set_orchestra_whitelist_user_domains(items)


def clear_orchestra_whitelist_user_domains() -> bool:
    return set_orchestra_whitelist_user_domains([])


def get_orchestra_locked_map(askey: str) -> dict[str, int]:
    key = _normalize_askey(askey)
    data = _read_path_value(("orchestra", "locked", key), {})
    return data if isinstance(data, dict) else {}


def set_orchestra_locked_map(askey: str, data: dict[str, int]) -> bool:
    key = _normalize_askey(askey)
    _update_settings(lambda settings: _set_path_value(settings, ("orchestra", "locked", key), _as_dict(data)))
    return True


def set_orchestra_locked_state(
    locked_by_askey: dict[str, dict[str, int]],
    user_locked_by_askey: dict[str, list[str]],
) -> bool:
    """Все залоченные и пользовательские списки оркестратора одной транзакцией.

    Раньше это были 2 записи на каждый askey (18 полных пересборок настроек
    на одно событие LOCK/UNLOCK из потока чтения вывода winws2).
    """
    # несколько разных входных ключей могут нормализоваться в один askey
    # (напр. "TLS" и "tls") — MERGE просьба, не перезапись последним
    locked: dict[str, dict[str, int]] = {}
    for raw_key, raw_data in locked_by_askey.items():
        key = _normalize_askey(raw_key)
        bucket = locked.setdefault(key, {})
        for lookup_key, strategy in _as_dict(raw_data).items():
            target = _normalize_lookup_key(lookup_key)
            if target:
                bucket[target] = _as_int(strategy, 0, minimum=0)
    user_locked_merge: dict[str, list[str]] = {}
    for raw_key, raw_values in user_locked_by_askey.items():
        key = _normalize_askey(raw_key)
        bucket = user_locked_merge.setdefault(key, [])
        for item in _unique_str_list(raw_values):
            target = _normalize_lookup_key(item)
            if target and target not in bucket:
                bucket.append(target)
    user_locked = user_locked_merge

    def _mutator(data: dict[str, Any]) -> None:
        for key, mapping in locked.items():
            _set_path_value(data, ("orchestra", "locked", key), mapping)
        for key, values in user_locked.items():
            _set_path_value(data, ("orchestra", "user_locked", key), values)

    _update_settings(_mutator)
    return True


def set_orchestra_locked_strategy(askey: str, target: str, strategy: int) -> bool:
    key = _normalize_askey(askey)
    lookup_key = _normalize_lookup_key(target)
    if not lookup_key:
        return False

    def _mutator(data: dict[str, Any]) -> None:
        mapping = _as_dict(_get_path_value(data, ("orchestra", "locked", key), {}))
        mapping[lookup_key] = int(strategy)
        _set_path_value(data, ("orchestra", "locked", key), mapping)

    _update_settings(_mutator)
    return True


def remove_orchestra_locked_target(askey: str, target: str) -> bool:
    key = _normalize_askey(askey)
    lookup_key = _normalize_lookup_key(target)

    def _mutator(data: dict[str, Any]) -> None:
        mapping = _as_dict(_get_path_value(data, ("orchestra", "locked", key), {}))
        mapping.pop(lookup_key, None)
        _set_path_value(data, ("orchestra", "locked", key), mapping)

    _update_settings(_mutator)
    return True


def clear_orchestra_locked_map(askey: str) -> bool:
    return set_orchestra_locked_map(askey, {})


def get_orchestra_user_locked(askey: str) -> list[str]:
    key = _normalize_askey(askey)
    values = _read_path_value(("orchestra", "user_locked", key), [])
    return [_normalize_lookup_key(item) for item in _unique_str_list(values) if _normalize_lookup_key(item)]


def set_orchestra_user_locked(askey: str, values: list[str]) -> bool:
    key = _normalize_askey(askey)
    normalized = [_normalize_lookup_key(item) for item in _unique_str_list(values) if _normalize_lookup_key(item)]
    _update_settings(lambda data: _set_path_value(data, ("orchestra", "user_locked", key), normalized))
    return True


def add_orchestra_user_locked(askey: str, target: str) -> bool:
    items = get_orchestra_user_locked(askey)
    value = _normalize_lookup_key(target)
    if value and value not in items:
        items.append(value)
    return set_orchestra_user_locked(askey, items)


def remove_orchestra_user_locked(askey: str, target: str) -> bool:
    value = _normalize_lookup_key(target)
    items = [item for item in get_orchestra_user_locked(askey) if item != value]
    return set_orchestra_user_locked(askey, items)


def clear_orchestra_user_locked(askey: str) -> bool:
    return set_orchestra_user_locked(askey, [])


def get_orchestra_user_blocked(askey: str) -> dict[str, list[int]]:
    key = _normalize_askey(askey)
    data = _read_path_value(("orchestra", "user_blocked", key), {})
    return data if isinstance(data, dict) else {}


def set_orchestra_user_blocked(askey: str, data: dict[str, list[int]]) -> bool:
    key = _normalize_askey(askey)
    _update_settings(lambda settings: _set_path_value(settings, ("orchestra", "user_blocked", key), _as_dict(data)))
    return True


def set_orchestra_user_blocked_strategies(askey: str, target: str, strategies: list[int]) -> bool:
    key = _normalize_askey(askey)
    lookup_key = _normalize_lookup_key(target)
    if not lookup_key:
        return False

    def _mutator(data: dict[str, Any]) -> None:
        mapping = _as_dict(_get_path_value(data, ("orchestra", "user_blocked", key), {}))
        normalized = _unique_int_list(strategies)
        if normalized:
            mapping[lookup_key] = normalized
        else:
            mapping.pop(lookup_key, None)
        _set_path_value(data, ("orchestra", "user_blocked", key), mapping)

    _update_settings(_mutator)
    return True


def remove_orchestra_user_blocked_target(askey: str, target: str) -> bool:
    key = _normalize_askey(askey)
    lookup_key = _normalize_lookup_key(target)

    def _mutator(data: dict[str, Any]) -> None:
        mapping = _as_dict(_get_path_value(data, ("orchestra", "user_blocked", key), {}))
        mapping.pop(lookup_key, None)
        _set_path_value(data, ("orchestra", "user_blocked", key), mapping)

    _update_settings(_mutator)
    return True


def clear_orchestra_user_blocked(askey: str) -> bool:
    return set_orchestra_user_blocked(askey, {})


def get_orchestra_history() -> dict[str, Any]:
    data = _read_path_value(("orchestra", "history"), {})
    return data if isinstance(data, dict) else {}


def set_orchestra_history(data: dict[str, Any]) -> bool:
    _update_settings(lambda settings: _set_path_value(settings, ("orchestra", "history"), _as_dict(data)))
    return True


def get_orchestra_history_for_target(target: str) -> dict[str, Any]:
    lookup_key = _normalize_lookup_key(target)
    return copy.deepcopy(get_orchestra_history().get(lookup_key, {}))


def set_orchestra_history_for_targets(items: dict[str, dict[str, Any]]) -> int:
    """Записывает историю нескольких целей одной транзакцией."""
    normalized_items = {
        lookup_key: _as_dict(data)
        for target, data in _as_dict(items).items()
        if (lookup_key := _normalize_lookup_key(target))
    }
    if not normalized_items:
        return 0

    def _mutator(settings: dict[str, Any]) -> None:
        history = _as_dict(_get_path_value(settings, ("orchestra", "history"), {}))
        history.update(normalized_items)
        _set_path_value(settings, ("orchestra", "history"), history)

    _update_settings(_mutator)
    return len(normalized_items)


def remove_orchestra_history_target(target: str) -> bool:
    lookup_key = _normalize_lookup_key(target)

    def _mutator(settings: dict[str, Any]) -> None:
        history = _as_dict(_get_path_value(settings, ("orchestra", "history"), {}))
        history.pop(lookup_key, None)
        _set_path_value(settings, ("orchestra", "history"), history)

    _update_settings(_mutator)
    return True


def clear_orchestra_history() -> bool:
    return set_orchestra_history({})


# ─────────────────────────────────────────────────────────────────────────
# Разовый импорт из settings.sqlite3 zapretgui (read-only)
# ─────────────────────────────────────────────────────────────────────────

def _read_zapretgui_section(settings_db_path: Path) -> dict[str, Any] | None:
    """Читает раздел orchestra из базы zapretgui (их схема settings_sections).

    Открытие строго read-only (mode=ro); при отсутствии файла/таблицы/раздела
    возвращает None вместо ошибки.
    """
    if not settings_db_path.is_file():
        return None
    connection: sqlite3.Connection | None = None
    try:
        uri = settings_db_path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
        row = connection.execute(
            "SELECT payload FROM settings_sections WHERE section='orchestra'"
        ).fetchone()
        if row is None:
            return None
        return normalize_orchestra(json.loads(str(row[0])))
    except (sqlite3.Error, json.JSONDecodeError, OSError, ValueError):
        return None
    finally:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass


def _is_default_orchestra(data: dict[str, Any]) -> bool:
    return data == default_orchestra()


def _merge_orchestra(ours: dict[str, Any], theirs: dict[str, Any]) -> dict[str, Any]:
    """Слияние разделов с приоритетом наших данных (наш ключ перекрывает их)."""
    defaults = default_orchestra()

    # settings: значение приоритетно, если оно не дефолт; иначе берём их значение.
    settings: dict[str, Any] = dict(defaults["settings"])
    for key in defaults["settings"]:
        if ours["settings"].get(key) != defaults["settings"][key]:
            settings[key] = ours["settings"][key]
        elif theirs["settings"].get(key) != defaults["settings"][key]:
            settings[key] = theirs["settings"][key]

    # whitelist: уникальное объединение, наши домены первыми.
    ours_whitelist = list(ours["whitelist"]["user_domains"])
    whitelist = ours_whitelist + [
        item for item in theirs["whitelist"]["user_domains"] if item not in set(ours_whitelist)
    ]

    locked = {key: {**theirs["locked"][key], **ours["locked"][key]} for key in ORCHESTRA_ASKEYS}

    user_locked = {}
    for key in ORCHESTRA_ASKEYS:
        ours_list = list(ours["user_locked"][key])
        user_locked[key] = ours_list + [item for item in theirs["user_locked"][key] if item not in set(ours_list)]

    user_blocked = {key: {**theirs["user_blocked"][key], **ours["user_blocked"][key]} for key in ORCHESTRA_ASKEYS}

    # history: по цели и стратегии; метрики наши перекрывают их метрики.
    history: dict[str, Any] = copy.deepcopy(theirs["history"])
    for target, strategies in ours["history"].items():
        existing = dict(history.get(target, {}))
        for strategy, metrics in strategies.items():
            base = dict(existing.get(strategy, {}))
            base.update(metrics)
            existing[strategy] = base
        history[target] = existing

    return {
        "settings": settings,
        "whitelist": {"user_domains": whitelist},
        "locked": locked,
        "user_locked": user_locked,
        "user_blocked": user_blocked,
        "history": history,
    }


def _count_history(doc: dict[str, Any]) -> int:
    return sum(len(strategies) for strategies in doc["history"].values())


def import_from_zapretgui(settings_db_path: str | Path | None = None) -> dict[str, int]:
    """Разовый импорт раздела orchestra из settings.sqlite3 zapretgui (read-only).

    Без аргумента берётся user/settings.sqlite3 активной установки
    (orch.infra.layout.APPLICATION_PATHS.install_root).

    Если наша база пустая (раздел совпадает с дефолтами) — данные донора
    записываются целиком; иначе выполняется merge с приоритетом наших данных.
    Возвращает счётчики:

    - ``found``        — 1, если источник прочитан (файл/таблица/раздел есть);
    - ``imported``     — 1, если в нашу базу записаны новые данные;
    - ``merged``       — 1, если выполнялось слияние (0 — чистый импорт);
    - ``locked`` / ``user_locked`` / ``user_blocked`` / ``history`` /
      ``whitelist``   — сколько записей этого вида добавилось в нашу базу;
      при чистом импорте — полное количество, при merge — только новые;
    - ``settings``     — сколько ключей настроек получило значение донора.
    """
    counters = {
        "found": 0,
        "imported": 0,
        "merged": 0,
        "locked": 0,
        "user_locked": 0,
        "user_blocked": 0,
        "history": 0,
        "whitelist": 0,
        "settings": 0,
    }
    if settings_db_path is None:
        from orch.infra.layout import APPLICATION_PATHS

        settings_db_path = APPLICATION_PATHS.install_root / "user" / "settings.sqlite3"
    theirs = _read_zapretgui_section(Path(settings_db_path))
    if theirs is None:
        return counters
    counters["found"] = 1

    with _LOCK:
        connection = _get_connection_locked()
        ours = _read_orchestra_from_db_locked(connection)

    if _is_default_orchestra(ours):
        result = theirs
    else:
        counters["merged"] = 1
        result = _merge_orchestra(ours, theirs)
        if result == ours:
            return counters

    _update_settings(lambda data: _set_path_value(data, ("orchestra",), result))
    counters["imported"] = 1

    if counters["merged"]:
        counters["locked"] = max(0, _count_locked(result) - _count_locked(ours))
        counters["user_locked"] = max(0, _count_user_locked(result) - _count_user_locked(ours))
        counters["user_blocked"] = max(0, _count_user_blocked(result) - _count_user_blocked(ours))
        counters["history"] = max(0, _count_history(result) - _count_history(ours))
        counters["whitelist"] = max(
            0,
            len(result["whitelist"]["user_domains"]) - len(ours["whitelist"]["user_domains"]),
        )
        counters["settings"] = sum(
            1
            for key in result["settings"]
            if ours["settings"].get(key) == default_orchestra()["settings"][key]
            and result["settings"][key] != ours["settings"].get(key)
        )
    else:
        counters["locked"] = _count_locked(result)
        counters["user_locked"] = _count_user_locked(result)
        counters["user_blocked"] = _count_user_blocked(result)
        counters["history"] = _count_history(result)
        counters["whitelist"] = len(result["whitelist"]["user_domains"])
        counters["settings"] = sum(
            1
            for key in default_orchestra()["settings"]
            if result["settings"].get(key) != default_orchestra()["settings"][key]
        )
    return counters


def _count_locked(doc: dict[str, Any]) -> int:
    return sum(len(mapping) for mapping in doc["locked"].values())


def _count_user_locked(doc: dict[str, Any]) -> int:
    return sum(len(items) for items in doc["user_locked"].values())


def _count_user_blocked(doc: dict[str, Any]) -> int:
    return sum(len(mapping) for mapping in doc["user_blocked"].values())


# ─────────────────────────────────────────────────────────────────────────
# Наблюдаемые процессы (docs/process-attribution.md §4): отдельная таблица
# process_observations, а не JSON-секция — пишется на каждое событие лога.
# ─────────────────────────────────────────────────────────────────────────

PROCESS_OBSERVATIONS_LIMIT_MAX = 5000


def _now_iso() -> str:
    """Локальный ISO-таймстамп наблюдения (как ts SSE-событий лога)."""
    from datetime import datetime

    return datetime.now().isoformat(timespec="seconds")


def _normalize_process_observation_name(name: object) -> str:
    """Имя процесса для PK таблицы: basename exe в нижнем регистре (см. core/pid_rules)."""
    raw = _as_clean_str(name)
    if not raw:
        return ""
    return raw.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()


def upsert_process_observation(
    name: object,
    pid: object = None,
    *,
    connections_delta: int = 1,
    seen_at: str | None = None,
) -> dict[str, Any] | None:
    """Событие «процесс ``name`` с pid ``pid`` замечен»: upsert строки наблюдения.

    ``process_observations(name PK, last_pid, connections, first_seen, last_seen)``:
    ``connections`` копится, ``last_pid``/``last_seen`` перезаписываются,
    ``first_seen`` ставится один раз. Возвращает запись после upsert (или ``None``,
    если имя пустое — событие без процесса не пишем). Никогда не падает на
    битом pid: ``None`` вместо него.
    """
    key = _normalize_process_observation_name(name)
    if not key:
        return None
    pid_value = _as_int(pid, 0, minimum=0) if pid is not None else 0
    delta = max(0, _as_int(connections_delta, 1, minimum=0))
    moment = str(seen_at or _now_iso())
    with _LOCK:
        connection = _get_connection_locked()
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                """
                INSERT INTO process_observations(name, last_pid, connections, first_seen, last_seen)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    last_pid=excluded.last_pid,
                    connections=process_observations.connections + excluded.connections,
                    last_seen=excluded.last_seen
                """,
                (key, pid_value, delta, moment, moment),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        row = connection.execute(
            "SELECT name, last_pid, connections, first_seen, last_seen "
            "FROM process_observations WHERE name=?",
            (key,),
        ).fetchone()
    if row is None:
        return None
    return {
        "name": str(row[0]),
        "pid": int(row[1] or 0) or None,
        "connections": int(row[2] or 0),
        "first_seen": str(row[3] or ""),
        "last_seen": str(row[4] or ""),
    }


def get_process_observations(limit: int = 500) -> list[dict[str, Any]]:
    """Наблюдаемые процессы, свежие сверху: ``[{name, pid, connections, first_seen, last_seen}]``.

    ``pid`` — последний замеченный (``None``, если событие пришло без pid).
    Лимит клампится в ``1..PROCESS_OBSERVATIONS_LIMIT_MAX``.
    """
    capped = _as_int(limit, 500, minimum=1, maximum=PROCESS_OBSERVATIONS_LIMIT_MAX)
    with _LOCK:
        connection = _get_connection_locked()
        try:
            rows = connection.execute(
                "SELECT name, last_pid, connections, first_seen, last_seen "
                "FROM process_observations ORDER BY last_seen DESC, name ASC LIMIT ?",
                (capped,),
            ).fetchall()
        except sqlite3.OperationalError:
            return []  # таблицы ещё нет (старая база до первого upsert) — пусто
    return [
        {
            "name": str(row[0]),
            "pid": int(row[1] or 0) or None,
            "connections": int(row[2] or 0),
            "first_seen": str(row[3] or ""),
            "last_seen": str(row[4] or ""),
        }
        for row in rows
    ]


def clear_process_observations() -> int:
    """Чистит наблюдения процессов; возвращает число удалённых строк."""
    with _LOCK:
        connection = _get_connection_locked()
        cursor = connection.execute("DELETE FROM process_observations")
        deleted = int(cursor.rowcount or 0)
    return max(0, deleted)


# ─────────────────────────────────────────────────────────────────────────

__all__ = [
    "DATABASE_FILE_NAME",
    "ORCHESTRA_ASKEYS",
    "PROCESS_OBSERVATIONS_LIMIT_MAX",
    "SECTION_DIRECT_OK",
    "SECTION_LEARNING_RTT",
    "SECTION_ORCHESTRA",
    "SECTION_PARKED",
    "SECTION_PRIORS",
    "SECTION_PROBE_RESULTS",
    "SECTION_STRATEGY_CATALOG",
    "add_orchestra_user_locked",
    "add_orchestra_whitelist_domain",
    "get_learning_rtt",
    "learning_rtt_buckets",
    "record_learning_rtt",
    "reset_orchestra_learning",
    "clear_orchestra_history",
    "clear_orchestra_locked_map",
    "clear_orchestra_user_blocked",
    "clear_orchestra_user_locked",
    "clear_orchestra_whitelist_user_domains",
    "clear_process_observations",
    "close_database",
    "default_orchestra",
    "default_orchestra_locked_maps",
    "default_orchestra_settings",
    "default_orchestra_user_blocked_maps",
    "default_orchestra_user_locked_maps",
    "get_database_path",
    "get_json_section",
    "get_orchestra_auto_restart_on_discord_fail",
    "get_orchestra_discord_fails_for_restart",
    "get_orchestra_history",
    "get_orchestra_history_for_target",
    "get_orchestra_keep_debug_file",
    "get_orchestra_lock_successes",
    "get_orchestra_locked_map",
    "get_orchestra_settings",
    "get_orchestra_strict_detection",
    "get_orchestra_unlock_fails",
    "get_orchestra_user_blocked",
    "get_orchestra_user_locked",
    "get_orchestra_whitelist_user_domains",
    "get_process_observations",
    "get_strategy_catalog",
    "import_from_zapretgui",
    "normalize_orchestra",
    "remove_orchestra_history_target",
    "remove_orchestra_locked_target",
    "remove_orchestra_user_blocked_target",
    "remove_orchestra_user_locked",
    "remove_orchestra_whitelist_domain",
    "set_database_path",
    "set_json_section",
    "set_orchestra_auto_restart_on_discord_fail",
    "set_orchestra_discord_fails_for_restart",
    "set_orchestra_history",
    "set_orchestra_history_for_targets",
    "set_orchestra_keep_debug_file",
    "set_orchestra_lock_successes",
    "set_orchestra_locked_map",
    "set_orchestra_locked_state",
    "set_orchestra_locked_strategy",
    "set_orchestra_settings",
    "set_orchestra_strict_detection",
    "set_orchestra_unlock_fails",
    "set_orchestra_user_blocked",
    "set_orchestra_user_blocked_strategies",
    "set_orchestra_user_locked",
    "set_orchestra_whitelist_user_domains",
    "set_strategy_catalog",
    "upsert_process_observation",
]
