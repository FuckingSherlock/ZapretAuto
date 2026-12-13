"""Зеркало поставки движка: data/engine (синка read-only из установки).

При старте приложения зеркало синкается из установки (``zapret_root``,
по умолчанию ``_runtime/engine``):

- ``exe/``         — все файлы, без вложенных каталогов;
- ``lua/``         — рекурсивно;
- ``bin/``         — рекурсивно;
- ``windivert.filter/`` — рекурсивно;

Пользовательские каталоги создаются в ``data/engine/user/{lua,logs,winws2}``.
Установка модифицируется НИКОГДА — оттуда файлы только читаются (sha256/copy).
Кэш манифеста ``data/engine/.mirror.json`` хранит sha256+size последней
скопированной версии: файл не копируется заново, если хэш в установке
совпадает с манифестом. ``verify_mirror()`` сверяет зеркало с установкой
напрямую и возвращает список расхождений.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orch.infra.layout import Layout
from orch.infra.logger import log

MANIFEST_FILE_NAME = ".mirror.json"
MANIFEST_VERSION = 1

USER_DIR_NAMES = ("lua", "logs", "winws2")
_SHA256_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class MirrorItem:
    """Каталог поставки, попадающий в зеркало."""

    name: str
    recursive: bool


# exe/ в установке плоская (winws2.exe + dll/sys + критичные bat) — берём
# только файлы; остальные каталоги — рекурсивно.
MIRROR_ITEMS: tuple[MirrorItem, ...] = (
    MirrorItem("exe", False),
    MirrorItem("lua", True),
    MirrorItem("bin", True),
    MirrorItem("windivert.filter", True),
)


@dataclass(frozen=True)
class MirrorSyncResult:
    """Итог ensure_mirror: что скопировано/пропущено/не удалось."""

    copied: tuple[str, ...] = ()
    skipped: int = 0
    total: int = 0
    errors: tuple[str, ...] = ()
    user_dirs: tuple[str, ...] = field(default=())


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(_SHA256_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _manifest_path(layout: Layout) -> Path:
    return layout.engine_dir / MANIFEST_FILE_NAME


def _dest_file(layout: Layout, rel: str) -> Path:
    return layout.engine_dir.joinpath(*rel.split("/"))


def _load_manifest(layout: Layout) -> dict[str, Any]:
    path = _manifest_path(layout)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError, ValueError) as error:
        log(f"Манифест зеркала не прочитан ({error}); будет пересобран: {path}", "WARNING")
        return {}
    if not isinstance(data, dict):
        return {}
    files = data.get("files")
    return files if isinstance(files, dict) else {}


def _save_manifest(layout: Layout, files: dict[str, Any]) -> None:
    path = _manifest_path(layout)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": MANIFEST_VERSION, "files": {key: files[key] for key in sorted(files)}}
    tmp_path = path.with_name(path.name + ".tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=1)
        os.replace(tmp_path, path)
    except OSError as error:
        log(f"Не удалось сохранить манифест зеркала: {error}", "WARNING")


def _collect_source_files(layout: Layout) -> list[tuple[Path, str]]:
    """(абсолютный путь, относительный ключ через '/'): что берём из установки."""
    collected: list[tuple[Path, str]] = []
    for item in MIRROR_ITEMS:
        source_dir = layout.install_root / item.name
        if not source_dir.is_dir():
            continue
        if item.recursive:
            for path in sorted(source_dir.rglob("*")):
                if path.is_file():
                    collected.append((path, f"{item.name}/{path.relative_to(source_dir).as_posix()}"))
        else:
            for path in sorted(source_dir.iterdir()):
                if path.is_file():
                    collected.append((path, f"{item.name}/{path.name}"))
    return collected


def ensure_mirror(layout: Layout) -> MirrorSyncResult:
    """Синхронизирует зеркало data/engine из read-only установки.

    Трогает только зеркало: установку читаем (sha256 + копирование источника).
    Файл пропускается, если его sha256 в установке совпадает с манифестом.
    """
    install_root = layout.install_root
    if not install_root.is_dir():
        raise FileNotFoundError(f"Установка Zapret не найдена (read-only): {install_root}")

    engine_dir = layout.engine_dir
    engine_dir.mkdir(parents=True, exist_ok=True)

    sources = _collect_source_files(layout)
    manifest = _load_manifest(layout)

    copied: list[str] = []
    skipped = 0
    errors: list[str] = []

    for source, rel in sources:
        try:
            sha = _sha256(source)
        except OSError as error:
            errors.append(f"{rel}: {error}")
            continue
        entry = manifest.get(rel)
        dest = _dest_file(layout, rel)
        if (
            isinstance(entry, dict)
            and entry.get("sha256") == sha
            and dest.is_file()
        ):
            skipped += 1
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp_dest = dest.with_name(dest.name + ".tmp")
            shutil.copyfile(source, tmp_dest)
            os.replace(tmp_dest, dest)
            manifest[rel] = {"sha256": sha, "size": source.stat().st_size}
            copied.append(rel)
        except OSError as error:
            errors.append(f"{rel}: {error}")

    # Пользовательская зона зеркала:.runtime-конфиг, learned-lua, whitelist,
    # логи оркестратора и память движка (--writable).
    user_dirs: list[str] = []
    for name in USER_DIR_NAMES:
        user_path = layout.user_dir / name
        try:
            user_path.mkdir(parents=True, exist_ok=True)
            user_dirs.append(str(user_path))
        except OSError as error:
            errors.append(f"user/{name}: {error}")

    if copied or errors:
        _save_manifest(layout, manifest)

    if copied:
        log(f"Зеркало движка: скопировано {len(copied)}, пропущено {skipped} из {len(sources)}", "INFO")
    if errors:
        log(f"Зеркало движка: ошибки синка ({len(errors)}): {errors[0]}", "WARNING")

    return MirrorSyncResult(
        copied=tuple(copied),
        skipped=skipped,
        total=len(sources),
        errors=tuple(errors),
        user_dirs=tuple(user_dirs),
    )


def verify_mirror(layout: Layout) -> list[str]:
    """Возвращает список расхождений зеркала с установкой.

    Проверяются sha256 всех файлов поставки и отсутствие лишних файлов
    в зеркальных каталогах. Пустой список — зеркало в порядке.
    """
    install_root = layout.install_root
    if not install_root.is_dir():
        return [f"установка не найдена: {install_root}"]
    engine_dir = layout.engine_dir
    if not engine_dir.is_dir():
        return [f"зеркало ещё не создано: {engine_dir}"]

    issues: list[str] = []
    sources = _collect_source_files(layout)
    source_keys = {rel for _, rel in sources}

    for source, rel in sources:
        dest = _dest_file(layout, rel)
        if not dest.is_file():
            issues.append(f"отсутствует в зеркале: {rel}")
            continue
        try:
            if _sha256(dest) != _sha256(source):
                issues.append(f"расхождение с установкой (sha256): {rel}")
        except OSError as error:
            issues.append(f"не прочитан: {rel}: {error}")

    # Лишние файлы в зеркале (не из установки).
    for item in MIRROR_ITEMS:
        mirror_dir = engine_dir / item.name
        if not mirror_dir.is_dir():
            issues.append(f"нет каталога зеркала: {item.name}/")
            continue
        if item.recursive:
            candidates = mirror_dir.rglob("*")
        else:
            candidates = (path for path in mirror_dir.iterdir() if path.is_file())
        for path in candidates:
            if not path.is_file():
                continue
            rel = f"{item.name}/{path.relative_to(mirror_dir).as_posix()}"
            if rel not in source_keys:
                issues.append(f"лишний файл в зеркале: {rel}")

    return issues


def get_mirror_status() -> dict[str, object]:
    """Сводное состояние зеркала для API: {"ok": bool, "diff": [расхождения]}.

    Использует активный Layout (orch.infra.layout.APPLICATION_PATHS).
    Дёшево на частых вызовах не делать: verify_mirror читает sha256 всех файлов —
    вызывающий слой обязан кэшировать (см. сервис).
    """
    from orch.infra.layout import APPLICATION_PATHS

    diff = verify_mirror(APPLICATION_PATHS)
    return {"ok": not diff, "diff": diff}


__all__ = [
    "MANIFEST_FILE_NAME",
    "MIRROR_ITEMS",
    "MirrorItem",
    "MirrorSyncResult",
    "ensure_mirror",
    "verify_mirror",
    "get_mirror_status",
]
