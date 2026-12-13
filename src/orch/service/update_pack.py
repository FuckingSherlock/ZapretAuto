"""Формат v2: один индекс и один пакет независимо сжатых блоков."""

from __future__ import annotations

import hashlib
import json
import re
import zlib
from pathlib import Path
from typing import Any

INDEX_NAME = "ZapretAuto-index-v2.json"
INDEX_PATH = "_runtime/" + INDEX_NAME
PACK_NAME = "ZapretAuto-update-v2.pack"
BACKEND = "ZapretAuto.Backend.exe"
VERSION_PATH = "_runtime/version.txt"
BLOCK_SIZE = 1024 * 1024
MAX_MANIFEST = 8 * 1024 * 1024
MAX_COMPONENT = 512 * 1024 * 1024
MAX_FILES = 20_000
MAX_PACK = (2**31) - 1
MAX_EXPANDED = 4 * 1024**3
HASH = re.compile(r"[0-9a-f]{64}")
_RESERVED = re.compile(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$")


def valid_path(value: Any) -> str:
    """Тот же набор допустимых путей, что у помощника установки Windows."""
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise ValueError("Некорректный путь в манифесте")
    parts = value.split("/")
    if any(not re.fullmatch(r"[A-Za-z0-9._+() @-]{1,255}", part)
           or part.endswith((" ", ".")) or _RESERVED.fullmatch(part) for part in parts):
        raise ValueError("Недопустимое имя файла в манифесте")
    if value != BACKEND and not (parts[0] == "_runtime" and len(parts) > 1):
        raise ValueError("Путь компонента вне каталога приложения")
    if value.casefold() == INDEX_PATH.casefold() or value.casefold().startswith(INDEX_PATH.casefold() + "/"):
        raise ValueError("Служебное имя индекса обновления")
    return value


def _digest(value: Any) -> str:
    if not isinstance(value, str) or not HASH.fullmatch(value):
        raise ValueError("Некорректная контрольная сумма")
    return value


def _number(value: Any, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("Недопустимый размер или смещение в индексе")
    return value


def parse_index(data: bytes, version: str | None = None) -> dict[str, Any]:
    """Проверить весь индекс до первого Range. URL не принимаются из JSON."""
    if len(data) > MAX_MANIFEST:
        raise ValueError("Превышен размер индекса обновления")
    index = json.loads(data)
    if (not isinstance(index, dict) or type(index.get("format")) is not int or index["format"] != 2
            or not isinstance(index.get("version"), str) or (version is not None and index["version"] != version)
            or index.get("pack") != PACK_NAME or type(index.get("block_size")) is not int
            or index["block_size"] != BLOCK_SIZE):
        raise ValueError("Неподдерживаемый индекс обновления")
    pack_size = _number(index.get("pack_size"), 1, MAX_PACK)
    blocks, files = index.get("blocks"), index.get("files")
    if (not isinstance(blocks, list) or not 1 <= len(blocks) <= 32_768
            or not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES):
        raise ValueError("Некорректное количество блоков или компонентов")
    hashes: set[str] = set()
    offset = 0
    for block in blocks:
        if not isinstance(block, dict):
            raise ValueError("Некорректный блок обновления")
        digest = _digest(block.get("sha256"))
        _digest(block.get("compressed_sha256"))
        _number(block.get("size"), 1, BLOCK_SIZE)
        if digest in hashes or _number(block.get("offset"), 0, pack_size) != offset:
            raise ValueError("Повтор или пропуск в таблице блоков")
        hashes.add(digest)
        offset += _number(block.get("length"), 1, BLOCK_SIZE + 4096)
    if offset != pack_size:
        raise ValueError("Размер пакета не соответствует индексу")

    paths: set[str] = set()
    parents: set[str] = set()
    layouts: dict[str, tuple[int, list[int]]] = {}
    used: set[int] = set()
    total = 0
    for entry in files:
        if not isinstance(entry, dict):
            raise ValueError("Некорректная запись компонента")
        path = valid_path(entry.get("path")).casefold()
        if path in paths:
            raise ValueError("Повторяющийся путь компонента")
        paths.add(path)
        parts = path.split("/")
        parents.update("/".join(parts[:i]) for i in range(2, len(parts)))
        digest = _digest(entry.get("sha256"))
        size = _number(entry.get("size"), 0, MAX_COMPONENT)
        if path == VERSION_PATH and (entry["path"] != VERSION_PATH or not 1 <= size <= 128):
            raise ValueError("Недопустимый файл версии")
        total += size
        refs = entry.get("blocks")
        if (total > MAX_EXPANDED or not isinstance(refs, list)
                or len(refs) != (size + BLOCK_SIZE - 1) // BLOCK_SIZE):
            raise ValueError("Некорректная длина компонента")
        for i, ref in enumerate(refs):
            _number(ref, 0, len(blocks) - 1)
            if blocks[ref]["size"] != min(BLOCK_SIZE, size - i * BLOCK_SIZE):
                raise ValueError("Размер блока не соответствует компоненту")
            used.add(ref)
        if layouts.setdefault(digest, (size, refs)) != (size, refs):
            raise ValueError("Разные описания одного и того же файла")
    if not {BACKEND.casefold(), VERSION_PATH} <= paths or len(used) != len(blocks) or paths & parents:
        raise ValueError("Неполный или противоречивый индекс обновления")
    return index


def unpack_block(block: dict[str, Any], data: bytes) -> bytes:
    if len(data) != block["length"] or hashlib.sha256(data).hexdigest() != block["compressed_sha256"]:
        raise ValueError("Повреждён сжатый блок обновления")
    decoder = zlib.decompressobj()
    raw = decoder.decompress(data, block["size"] + 1)
    if (not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
            or len(raw) != block["size"] or hashlib.sha256(raw).hexdigest() != block["sha256"]):
        raise ValueError("Повреждён распакованный блок обновления")
    return raw


def write_pack(destination: Path, staged: Path, version: str) -> None:
    """Один и тот же индекс публикуется отдельно и попадает в полный ZIP."""
    if (staged / VERSION_PATH).read_text(encoding="utf-8").strip() != version:
        raise ValueError("Версия комплекта не соответствует версии релиза")
    destination.mkdir()
    files = [staged / BACKEND]
    files.extend(path for path in sorted((staged / "_runtime").rglob("*"))
                 if path.is_file() and path != staged / INDEX_PATH)
    entries, blocks = [], []
    known: dict[str, int] = {}
    with (destination / PACK_NAME).open("xb") as pack:
        for path in files:
            digest = hashlib.sha256()
            refs = []
            size = 0
            with path.open("rb") as stream:
                while raw := stream.read(BLOCK_SIZE):
                    digest.update(raw)
                    size += len(raw)
                    key = hashlib.sha256(raw).hexdigest()
                    if key not in known:
                        data = zlib.compress(raw, 4)
                        known[key] = len(blocks)
                        blocks.append({
                            "offset": pack.tell(), "length": len(data), "size": len(raw),
                            "sha256": key, "compressed_sha256": hashlib.sha256(data).hexdigest(),
                        })
                        pack.write(data)
                    refs.append(known[key])
            entries.append({"path": path.relative_to(staged).as_posix(), "sha256": digest.hexdigest(),
                            "size": size, "blocks": refs})
        index = {"format": 2, "version": version, "pack": PACK_NAME, "pack_size": pack.tell(),
                 "block_size": BLOCK_SIZE, "blocks": blocks, "files": entries}
    data = json.dumps(index, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    parse_index(data, version)
    (destination / INDEX_NAME).write_bytes(data)
    (staged / INDEX_PATH).write_bytes(data)
