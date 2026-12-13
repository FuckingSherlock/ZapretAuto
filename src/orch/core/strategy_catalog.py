"""Каталог готовых стратегий: импорт из установки zapretgui (движок winws2).

Источник — файлы ``<install_root>/system/strategy_catalogs/winws2/
{http80,tcp,udp,voice}.txt`` поставки zapretgui (winws1 игнорируется: наш
движок — winws2). Формат файла: секции ``[ключ]``, разделённые пустыми
строками; до первой строки ``--*`` внутри секции — мета-строки ``name=`` /
``old_name=`` / ``label=`` / ``author=`` / ``description=``; все строки с
``--`` и далее — args записи (склеиваются через ``\\n``).

Правила парсера перенесены из донора ``zapretgui-src/src/profile/
strategy_catalog.py``:

- id живут внутри своего каталога: одинаковый ключ в http80 и tcp — разные
  записи (между файлами дедупа нет); повтор ``[key]`` в одном файле —
  побеждает последняя копия;
- запись с профильной строкой в args (``--new``, ``--filter-*``,
  ``--hostlist*``, ``--ipset*``, ``--name*``, ``--skip*``) отбрасывается
  (warning в журнал, не исключение);
- запись без единой строки ``--lua-desync=`` в args отбрасывается;
- ``label`` нормализуется в lower; вне набора донора
  (recommended/stock/experimental/caution/game/stable) — пустая строка,
  запись не отбрасывается;
- отсутствующий/нечитаемый файл даёт пустой список, импорт не падает.

Хранение: секция ``strategy_catalog`` нашего хранилища
(``orch.infra.storage``); записи обогащаются полями ``catalog`` /
``target_askey`` / ``enabled`` / ``imported_ts`` / ``blob_refs``.
``target_askey`` — ключ circular-блока circular-config
(``--lua-desync=circular_quality:key=...``). Повторный импорт перезаписывает
секцию целиком (источник истины — файлы оригинала), сохраняя пользовательский
флаг ``enabled`` по совпадению (catalog, key).
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from orch.infra import storage
from orch.infra.logger import log

# Каталоги-файлы поставки (winws1 игнорируем — наш движок winws2).
CATALOG_FILES: tuple[str, ...] = ("http80", "tcp", "udp", "voice")

# Ключ circular-блока circular-config для каждого каталога
# (--lua-desync=circular_quality:key=tls|http|quic|discord|...|unknown).
TARGET_BLOCK_BY_CATALOG: dict[str, str] = {
    "http80": "http",
    "tcp": "tls",
    "udp": "unknown",
    "voice": "discord",
}

# Подкаталог каталогов стратегий установки (движок winws2).
CATALOG_ENGINE = "winws2"

# Мета-поля записи каталога (строки до первой --строки секции).
_META_KEYS = frozenset({"name", "old_name", "label", "author", "description"})

# Валидные значения label донора; пустое/невалидное нормализуется в "".
_VALID_LABELS = frozenset({"recommended", "stock", "experimental", "caution", "game", "stable"})

# Профильные строки: запись с любой из них в args отбрасывается.
_PROFILE_SCOPED_PREFIXES = ("--filter-", "--hostlist", "--ipset", "--name", "--skip")

# Ссылки на blobs в args: ``:blob=<имя>`` и ``:fake_blob=<имя>``.
_BLOB_REF_RE = re.compile(r"(?:^|[:\s])(?:fake_)?blob=([^:\s]+)")


def _is_profile_scoped_line(line: str) -> bool:
    """True для строк профиля, недопустимых в готовой стратегии (``--new`` и т.п.).

    Как ``profile.strategy_catalog._profile_scoped_lines`` донора: такие строки
    меняют область действия профиля, а не готовой стратегии.
    """
    lowered = str(line or "").strip().lower()
    if not lowered:
        return False
    if lowered == "--new" or lowered.startswith("--new="):
        return True
    return lowered.startswith(_PROFILE_SCOPED_PREFIXES)


def _extract_blob_refs(args: str) -> list[str]:
    """Именованные blob-ссылки из args (``:blob=<имя>`` и ``:fake_blob=<имя>``).

    Hex-литералы ``0x...`` (инлайн-фейк без имени) ссылками не считаются:
    как у донора, значение blob=/fake_blob= — «имя из --blob= или 0xHEX».
    """
    refs: list[str] = []
    for match in _BLOB_REF_RE.finditer(str(args or "")):
        name = match.group(1)
        if not name or name.lower().startswith("0x"):
            continue
        if name not in refs:
            refs.append(name)
    return refs


def parse_catalog_text(text: str) -> list[dict]:
    """Разбирает текст каталога стратегий в список записей (правила донора).

    Одна запись: ``{"key", "name", "old_name", "label", "author",
    "description", "args"}``. Чистая функция (только журналирование отбросов):
    повтор ``[key]`` — побеждает последняя копия (позиция — от первой копии,
    как в доноре); профильные строки в args и отсутствие строк
    ``--lua-desync=`` отбрасывают запись с warning в журнал.
    """
    entries: dict[str, dict] = {}
    seen_keys: set[str] = set()
    current_key: str | None = None
    current_name = ""
    current_old_name = ""
    current_meta: dict[str, str] = {}
    current_args: list[str] = []

    def _flush() -> None:
        if not current_key:
            return
        args = "\n".join(line for line in current_args if line).strip()
        lines = args.splitlines() if args else []
        if any(_is_profile_scoped_line(line) for line in lines):
            log(f"StrategyCatalog: [{current_key}] пропущена — строки профиля в args", "WARNING")
            return
        if not any(line.lower().startswith("--lua-desync=") for line in lines):
            log(f"StrategyCatalog: [{current_key}] пропущена — нет строк --lua-desync=", "WARNING")
            return
        label = str(current_meta.get("label") or "").strip().lower()
        if label not in _VALID_LABELS:
            label = ""
        entries[current_key] = {
            "key": current_key,
            "name": current_name or current_key,
            "old_name": current_old_name,
            "label": label,
            "author": current_meta.get("author", ""),
            "description": current_meta.get("description", ""),
            "args": args,
        }

    for raw in str(text or "").splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            _flush()
            key = stripped[1:-1].strip()
            if key in seen_keys:
                log(f"StrategyCatalog: [{key}] повторяется — будет использована последняя копия", "WARNING")
            seen_keys.add(key)
            current_key = key
            current_name = key
            current_old_name = ""
            current_meta = {}
            current_args = []
            continue
        if current_key is None:
            continue
        if stripped.startswith("--"):
            current_args.append(stripped)
            continue
        if current_args:
            # строки после первой --строки — продолжение args (как в доноре)
            current_args.append(stripped)
            continue
        if "=" in stripped:
            meta_key, _, value = stripped.partition("=")
            meta_key = meta_key.strip().lower()
            if meta_key == "name":
                current_name = value.strip()
            elif meta_key == "old_name":
                current_old_name = value.strip()
            elif meta_key in _META_KEYS:
                current_meta[meta_key] = value.strip()

    _flush()
    return list(entries.values())


def _load_catalog_file(path: Path) -> list[dict]:
    """Читает и парсит один файл каталога; нечитаемый/отсутствующий — []."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        log(f"StrategyCatalog: файл не прочитан, пропущен: {path} ({error})", "WARNING")
        return []
    return parse_catalog_text(text)


def import_catalog_from_install() -> dict[str, int]:
    """Импортирует каталоги стратегий из установки zapretgui в хранилище.

    Читает файлы winws2 из ``<install_root>/system/strategy_catalogs``
    (layout-зависимость — только здесь), парсит и обогащает записи:

    - ``catalog``     — имя файла-источника (http80/tcp/udp/voice);
    - ``target_askey``— ключ circular-блока из TARGET_BLOCK_BY_CATALOG;
    - ``enabled``     — пользовательский флаг: переносится с предыдущего
      импорта по совпадению (catalog, key), у новых записей False;
    - ``imported_ts`` — момент импорта (epoch, int);
    - ``blob_refs``   — имена blobs, на которые ссылается args.

    Секция ``strategy_catalog`` перезаписывается целиком (источник истины —
    файлы оригинала). Возвращает счётчики ``{"http80": n, "tcp": n,
    "udp": n, "voice": n}``.
    """
    from orch.infra.layout import APPLICATION_PATHS

    catalog_dir = APPLICATION_PATHS.install_root / "system" / "strategy_catalogs" / CATALOG_ENGINE

    # Пользовательские флаги предыдущего импорта: (catalog, key) -> enabled.
    previous_enabled: dict[tuple[str, str], bool] = {}
    for old_entry in storage.get_strategy_catalog():
        if isinstance(old_entry, dict):
            lookup = (str(old_entry.get("catalog") or ""), str(old_entry.get("key") or ""))
            if lookup != ("", ""):
                previous_enabled[lookup] = bool(old_entry.get("enabled"))

    enriched: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for catalog_name in CATALOG_FILES:
        entries = _load_catalog_file(catalog_dir / f"{catalog_name}.txt")
        target_askey = TARGET_BLOCK_BY_CATALOG.get(catalog_name, "unknown")
        imported_ts = int(time.time())
        for entry in entries:
            record: dict[str, Any] = dict(entry)
            record["catalog"] = catalog_name
            record["target_askey"] = target_askey
            record["enabled"] = previous_enabled.get((catalog_name, str(entry.get("key") or "")), False)
            record["imported_ts"] = imported_ts
            record["blob_refs"] = _extract_blob_refs(str(entry.get("args") or ""))
            enriched.append(record)
        counts[catalog_name] = len(entries)

    storage.set_strategy_catalog(enriched)
    log(
        "Импорт каталога стратегий: "
        + ", ".join(f"{name}={counts.get(name, 0)}" for name in CATALOG_FILES),
        "INFO",
    )
    return counts


def _entry_report_key(entry: dict) -> str:
    """Ключ записи для отчёта вклейки (поле ``key``, fallback — ``name``)."""
    return str(entry.get("key") or entry.get("name") or "")


def _find_quality_block(
    lines: list[str], blocks: list[tuple[int, int]], askey: str
) -> int | None:
    """Индекс блока (диапазона строк) со строкой ``circular_quality:key=<askey>``.

    Берётся первое совпадение; строки ``--lua-desync=circular:...`` (без
    ``_quality``) целевыми не считаются. Граница ключа проверяется точно:
    ``key=tls2`` не совпадает с ``key=tls``.
    """
    marker = f"--lua-desync=circular_quality:key={askey}"
    for index, (start, end) in enumerate(blocks):
        for i in range(start, end):
            stripped = (lines[i] or "").strip()
            if stripped.startswith(marker):
                if stripped[len(marker):len(marker) + 1] in ("", ":"):
                    return index
    return None


# Blob-глобалы движка winws2: резолвятся zapret-lib.lua без объявления
# через --blob= (ссылки в каталоге донора на них — валидны).
_RUNTIME_GLOBAL_BLOBS: frozenset[str] = frozenset(
    {
        "fake_default_tls",
        "fake_default_http",
        "fake_default_quic",
        "fake_zero64",
        "fake_unknown_256",
    }
)


def append_enabled_to_source(
    source_text: str, entries: list[dict]
) -> tuple[str, list[str], list[str]]:
    """Вклеивает включённые записи каталога в текст circular-конфига.

    Для каждой записи с ``enabled=True`` и непустыми ``args`` находит блок
    по ``target_askey`` (блок между ``--new``, содержащий строку
    ``--lua-desync=circular_quality:key=<askey>``; первое совпадение) и
    вставляет строки args после последней строки ``--lua-desync=`` блока
    (перед закрывающим ``--new`` или EOF). Порядок записей сохраняется,
    каждая запись — отдельный цельный кусок строк; несколько записей одного
    блока вклеиваются друг за другом в порядке списка.

    Blob-валидация: каждая ссылка ``:blob=<имя>`` / ``:fake_blob=<имя>`` в
    args должна указывать на имя, объявленное строкой ``--blob=<имя>:...``
    где-то в source_text (hex-литералы ``0x...`` ссылками не считаются —
    как в ``_extract_blob_refs``). Записи с необъявленным blob или с
    ``target_askey``, для которого блок не найден, не вклеиваются — их
    ключи попадают в список пропущенных. Выключенные записи и записи с
    пустыми args просто игнорируются. Вклейка выполняется до renumber, так
    что номера новому тексту раздаёт ``renumber_circular_strategies`` как
    обычно: новые стратегии получают номера после донорских.

    Чистая функция: source_text не изменяется, side effects нет.

    Args:
        source_text: Текст circular-конфига (поставки).
        entries: Записи каталога (см. ``import_catalog_from_install``:
            ``enabled``, ``args``, ``target_askey``, ``key``).

    Returns:
        Кортеж (новый текст конфига, ключи вклеенных записей,
        ключи пропущенных записей).
    """
    if not entries:
        return source_text, [], []

    newline = "\r\n" if "\r\n" in source_text else "\n"
    lines = source_text.split(newline)

    # Объявленные blob-имена (преамбула файла: --blob=<имя>:...).
    # Плюс runtime-глобалы движка: они НЕ объявляются через --blob=, а
    # разрешаются blob() в zapret-lib.lua (fake_default_tls/http/quic и т.п.),
    # поэтому валидация их должна пропускать.
    declared_blobs: set[str] = set(_RUNTIME_GLOBAL_BLOBS)
    for raw in lines:
        stripped = (raw or "").strip()
        if stripped.startswith("--blob="):
            name = stripped[len("--blob="):].split(":", 1)[0].strip()
            if name:
                declared_blobs.add(name)

    # Блоки: диапазоны строк [start, end) между разделителями ``--new``.
    new_indices = [i for i, raw in enumerate(lines) if (raw or "").strip() == "--new"]
    blocks: list[tuple[int, int]] = []
    prev = 0
    for new_index in new_indices:
        blocks.append((prev, new_index))
        prev = new_index + 1
    blocks.append((prev, len(lines)))

    applied_keys: list[str] = []
    skipped_keys: list[str] = []
    # Индекс блока -> куски строк args (в порядке записей).
    pending: dict[int, list[list[str]]] = {}

    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("enabled"):
            continue  # выключенная запись не трогается
        raw_args = entry.get("args")
        if isinstance(raw_args, str):
            arg_lines = [line for line in raw_args.splitlines() if line.strip()]
        elif isinstance(raw_args, (list, tuple)):
            arg_lines = [str(line) for line in raw_args if str(line).strip()]
        else:
            arg_lines = []
        if not arg_lines:
            continue  # пустые args — вклеивать нечего

        key = _entry_report_key(entry)

        # Blob-валидация: все именованные ссылки должны быть объявлены.
        if any(ref not in declared_blobs for ref in _extract_blob_refs("\n".join(arg_lines))):
            skipped_keys.append(key)
            continue

        askey = str(entry.get("target_askey") or "").strip()
        block_index = _find_quality_block(lines, blocks, askey) if askey else None
        if block_index is None:
            skipped_keys.append(key)
            continue

        pending.setdefault(block_index, []).append(arg_lines)
        applied_keys.append(key)

    # Вставка: блоки обрабатываем снизу вверх, чтобы индексы не съехали.
    for block_index in sorted(pending, key=lambda idx: blocks[idx][0], reverse=True):
        start, end = blocks[block_index]
        insert_at = None
        for i in range(end - 1, start - 1, -1):
            if (lines[i] or "").strip().startswith("--lua-desync="):
                insert_at = i + 1
                break
        if insert_at is None:
            insert_at = end  # без стратегий — перед закрывающим --new (или EOF)
        lines[insert_at:insert_at] = [
            line for chunk in pending[block_index] for line in chunk
        ]

    return newline.join(lines), applied_keys, skipped_keys


__all__ = [
    "CATALOG_ENGINE",
    "CATALOG_FILES",
    "TARGET_BLOCK_BY_CATALOG",
    "append_enabled_to_source",
    "import_catalog_from_install",
    "parse_catalog_text",
]
