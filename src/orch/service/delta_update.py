"""Подготовка и применение компонентов обновления GitHub Releases."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .update_pack import (
    BLOCK_SIZE, HASH as _HASH, INDEX_NAME, INDEX_PATH, MAX_COMPONENT as _MAX_COMPONENT,
    MAX_FILES as _MAX_FILES, MAX_MANIFEST as _MAX_MANIFEST, PACK_NAME, VERSION_PATH,
    parse_index, unpack_block, valid_path as _valid_path,
)

_REPOSITORY = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9._-]{1,100}")
_TAG = re.compile(r"v?(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
_ALLOWED_HOSTS = {"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
_MAX_RANGE = 8 * 1024 * 1024


class _ReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        parsed = urlparse(newurl)
        if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_HOSTS or parsed.username or parsed.password:
            raise ValueError("Недопустимый адрес перенаправления GitHub")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url: str, limit: int) -> bytes:
    request = Request(url, headers={"User-Agent": "ZapretAuto", "Accept": "application/octet-stream"})
    with build_opener(_ReleaseRedirect()).open(request, timeout=30) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Ответ GitHub превышает допустимый размер")
    return data


def _download_range(url: str, offset: int, length: int, total: int) -> bytes:
    if not (0 <= offset < total and 0 < length <= _MAX_RANGE and offset + length <= total):
        raise ValueError("Недопустимый диапазон пакета обновления")
    end = offset + length - 1
    request = Request(url, headers={
        "User-Agent": "ZapretAuto", "Accept": "application/octet-stream",
        "Accept-Encoding": "identity", "Range": f"bytes={offset}-{end}",
    })
    try:
        with build_opener(_ReleaseRedirect()).open(request, timeout=30) as response:
            # При 200 не читаем тело вообще: это мог бы быть весь пакет.
            headers = response.headers
            if (response.status != 206 or headers.get("Content-Range") != f"bytes {offset}-{end}/{total}"
                    or headers.get("Content-Encoding", "identity").lower() != "identity"
                    or headers.get("Content-Length", str(length)) != str(length)):
                raise ValueError("Сервер не подтвердил запрошенный диапазон")
            data = response.read(length + 1)
    except HTTPError as exc:
        exc.close()
        raise ValueError(f"Ошибка загрузки диапазона: HTTP {exc.code}") from exc
    if len(data) != length:
        raise ValueError("Получен неполный или избыточный диапазон")
    return data


def _manifest(data: bytes, version: str) -> list[dict[str, Any]]:
    manifest = json.loads(data)
    if not isinstance(manifest, dict) or manifest.get("version") != version or not isinstance(manifest.get("files"), list):
        raise ValueError("Некорректный манифест обновления")
    files = manifest["files"]
    if not files or len(files) > _MAX_FILES:
        raise ValueError("Некорректное количество компонентов")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    sizes: dict[str, int] = {}
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("Некорректный компонент")
        path = _valid_path(item.get("path"))
        digest, size, asset = item.get("sha256"), item.get("size"), item.get("asset")
        if (not isinstance(digest, str) or not _HASH.fullmatch(digest)
                or type(size) is not int or size < 0 or size > _MAX_COMPONENT
                or asset != f"file-{digest}.zip"):
            raise ValueError("Некорректные данные компонента")
        key = path.casefold()
        if key in seen or (digest in sizes and sizes[digest] != size):
            raise ValueError("Повторяющийся компонент")
        seen.add(key)
        sizes[digest] = size
        result.append({"path": path, "sha256": digest, "size": size, "asset": asset})
    if "zapretauto.backend.exe" not in seen:
        raise ValueError("В манифесте отсутствует исполняемый файл")
    return result


def _safe_path(root: Path, relative: str) -> Path:
    path = root
    for part in PurePosixPath(relative).parts:
        path = path / part
        if path.is_symlink() or (path.exists() and getattr(path.lstat(), "st_file_attributes", 0) & 0x400):
            raise ValueError("Ссылка в пути компонента")
    return path


def _matches(root: Path, item: dict[str, Any]) -> bool:
    path = _safe_path(root, item["path"])
    try:
        if not path.is_file() or path.stat().st_size != item["size"]:
            return False
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == item["sha256"]
    except FileNotFoundError:
        return False


def _plan_file(item: dict[str, Any]) -> dict[str, Any]:
    # В частности, сервер не может добавить флаг удаления в план.
    return {key: item[key] for key in ("path", "size", "sha256")}


def _obsolete(root: Path, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Удалять только файлы прежней поставки, не изменённые пользователем."""
    inventory = _safe_path(root, INDEX_PATH)
    if not inventory.is_file():
        return []
    with inventory.open("rb") as stream:
        old = parse_index(stream.read(_MAX_MANIFEST + 1))
    current = {item["path"].casefold() for item in items}
    return [
        {**_plan_file(item), "delete": True} for item in old["files"]
        if item["path"].casefold() not in current and _matches(root, item)
    ]


def _scan(root: Path, index: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[int, tuple[str, int]]]:
    """За один проход сверить файлы и найти доступные локально блоки."""
    refs = {block["sha256"]: i for i, block in enumerate(index["blocks"])}
    local: dict[int, tuple[str, int]] = {}
    changed = []
    for item in index["files"]:
        path = _safe_path(root, item["path"])
        if not path.is_file() or path.stat().st_size > _MAX_COMPONENT:
            changed.append(item)
            continue
        file_hash = hashlib.sha256()
        size = 0
        with path.open("rb") as stream:
            while data := stream.read(BLOCK_SIZE):
                file_hash.update(data)
                ref = refs.get(hashlib.sha256(data).hexdigest())
                if ref is not None:
                    local.setdefault(ref, (item["path"], size))
                size += len(data)
        if size != item["size"] or file_hash.hexdigest() != item["sha256"]:
            changed.append(item)
        elif item["path"] == VERSION_PATH and path.read_text(encoding="utf-8").strip() != index["version"]:
            raise ValueError("Версия компонента не соответствует индексу")
    return changed, local


def _ranges(missing: set[int], blocks: list[dict[str, Any]]):
    """Объединять соседние запросы, но не захватывать уже имеющиеся блоки."""
    group: list[int] = []
    length = 0
    for ref in sorted(missing):
        size = blocks[ref]["length"]
        if group and (ref != group[-1] + 1 or length + size > _MAX_RANGE):
            yield group, length
            group, length = [], 0
        group.append(ref)
        length += size
    if group:
        yield group, length


def _assemble(
    root: Path, files_dir: Path, index: dict[str, Any], changed: list[dict[str, Any]],
    local: dict[int, tuple[str, int]], url: str, fetch: Callable[[str, int, int, int], bytes],
) -> int:
    blocks = index["blocks"]
    targets: dict[int, list[tuple[Path, int]]] = {}
    for item in changed:
        target = files_dir / item["sha256"]
        if target.exists():
            continue
        target.touch(exist_ok=False)
        for i, ref in enumerate(item["blocks"]):
            targets.setdefault(ref, []).append((target, i * BLOCK_SIZE))

    def store(ref: int, data: bytes) -> None:
        for target, position in targets[ref]:
            with target.open("r+b") as output:
                output.seek(position)
                output.write(data)

    for ref in targets.keys() & local.keys():
        relative, position = local[ref]
        with _safe_path(root, relative).open("rb") as stream:
            stream.seek(position)
            data = stream.read(blocks[ref]["size"])
        if hashlib.sha256(data).hexdigest() != blocks[ref]["sha256"]:
            raise ValueError("Локальный файл изменился во время подготовки")
        store(ref, data)

    downloaded = 0
    for group, length in _ranges(targets.keys() - local.keys(), blocks):
        start = blocks[group[0]]["offset"]
        data = fetch(url, start, length, index["pack_size"])
        if len(data) != length:
            raise ValueError("Некорректная длина диапазона")
        downloaded += length
        for ref in group:
            block = blocks[ref]
            offset = block["offset"] - start
            store(ref, unpack_block(block, data[offset:offset + block["length"]]))

    for item in changed:
        target = files_dir / item["sha256"]
        with target.open("rb") as stream:
            if (target.stat().st_size != item["size"]
                    or hashlib.file_digest(stream, "sha256").hexdigest() != item["sha256"]):
                raise ValueError("Контрольная сумма компонента не совпадает")
        if item["path"] == VERSION_PATH and target.read_text(encoding="utf-8").strip() != index["version"]:
            raise ValueError("Версия компонента не соответствует индексу")
    return downloaded


def _legacy_files(
    base: str, files_dir: Path, changed: list[dict[str, Any]], download: Callable[[str, int], bytes],
) -> int:
    downloaded = 0
    for item in changed:
        digest = item["sha256"]
        if (files_dir / digest).exists():
            continue
        archive = download(base + item["asset"], _MAX_COMPONENT)
        downloaded += len(archive)
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            members = bundle.infolist()
            if len(members) != 1 or members[0].filename != "content" or members[0].file_size != item["size"]:
                raise ValueError("Некорректный архив компонента")
            content = bundle.read(members[0])
        if hashlib.sha256(content).hexdigest() != digest:
            raise ValueError("Контрольная сумма компонента не совпадает")
        (files_dir / digest).write_bytes(content)
    return downloaded


def _secure_stage() -> Path:
    """Создаёт новый каталог, доступный только администраторам и SYSTEM."""
    if os.name != "nt":
        raise OSError("Установка обновлений поддерживается только в Windows")
    import ctypes
    from ctypes import wintypes

    class SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", wintypes.LPVOID),
            ("bInheritHandle", wintypes.BOOL),
        ]

    shell = ctypes.WinDLL("shell32", use_last_error=True)
    get_folder = shell.SHGetFolderPathW
    get_folder.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR]
    get_folder.restype = ctypes.c_long
    buffer = ctypes.create_unicode_buffer(32768)
    if get_folder(None, 0x23, None, 0, buffer) != 0:
        raise OSError("Не удалось определить ProgramData")
    program_data = Path(buffer.value)
    if not program_data.is_dir() or getattr(program_data.lstat(), "st_file_attributes", 0) & 0x400:
        raise OSError("ProgramData является ссылкой")
    stage = program_data / f"ZapretAuto-update-{uuid.uuid4().hex}"
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID), wintypes.LPVOID]
    convert.restype = wintypes.BOOL
    create = kernel.CreateDirectoryW
    create.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(SECURITY_ATTRIBUTES)]
    create.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel.LocalFree.restype = wintypes.HLOCAL
    descriptor = wintypes.LPVOID()
    if not convert("O:BAG:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)", 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attributes = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), descriptor, False)
        if not create(str(stage), ctypes.byref(attributes)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.LocalFree(descriptor)
    return stage


class DeltaUpdater:
    """Сравнивает установленную сборку с манифестом и проверяет компоненты."""

    def __init__(
        self, repository: str, root: Path, checker: Any, *,
        download: Callable[[str, int], bytes] | None = None,
        download_range: Callable[[str, int, int, int], bytes] | None = None,
        stage_factory: Callable[[], Path] | None = None,
    ) -> None:
        self.repository = repository
        self.root = Path(root)
        self.checker = checker
        self._download = download or _download
        self._download_range = download_range or _download_range
        self._stage_factory = stage_factory or _secure_stage
        self._stage: Path | None = None
        self._lock = threading.Lock()
        self._status: dict[str, Any] = {
            "state": "idle", "changed": 0, "bytes": 0, "message": None,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status.copy()

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._status["state"] in {"downloading", "ready", "applying"}:
                return self._status.copy()
            self._status = {"state": "downloading", "changed": 0, "bytes": 0, "message": None}
            threading.Thread(target=self._prepare, name="orch-delta-update", daemon=True).start()
            return self._status.copy()

    def _prepare(self) -> None:
        stage = None
        try:
            snapshot = self.checker.status()
            tag = snapshot.get("latest_version")
            if (not _REPOSITORY.fullmatch(self.repository)
                    or snapshot.get("state") != "available"
                    or not isinstance(tag, str) or not _TAG.fullmatch(tag)):
                raise ValueError("Нет доступного проверенного релиза")
            base = f"https://github.com/{self.repository}/releases/download/{tag}/"
            version = tag.removeprefix("v")
            try:
                raw = self._download(base + INDEX_NAME, _MAX_MANIFEST)
            except HTTPError as exc:
                exc.close()
                if exc.code != 404:
                    raise
                # Только отсутствие индекса означает старую схему. Нельзя
                # молча откатиться к v1 после ошибки верификации v2.
                raw = None
            if raw is not None:
                index = parse_index(raw, version)
                changed, local = _scan(self.root, index)
                removed = _obsolete(self.root, index["files"])
            else:
                items = _manifest(self._download(base + "ZapretAuto-manifest.json", _MAX_MANIFEST), version)
                changed = [item for item in items if not _matches(self.root, item)]
                removed = []
            count = len(changed) + len(removed)
            if not count:
                with self._lock:
                    self._status = {"state": "idle", "changed": 0, "bytes": 0, "message": "Все файлы актуальны."}
                return

            stage = self._stage_factory()
            files_dir = stage / "files"
            files_dir.mkdir()
            entries = [_plan_file(item) for item in changed] + removed
            if raw is not None:
                downloaded = _assemble(self.root, files_dir, index, changed, local,
                                       base + PACK_NAME, self._download_range)
                digest = hashlib.sha256(raw).hexdigest()
                (files_dir / digest).write_bytes(raw)
                entries.append({"path": INDEX_PATH, "size": len(raw), "sha256": digest})
            else:
                downloaded = _legacy_files(base, files_dir, changed, self._download)
            plan = {"root": str(self.root.resolve()), "version": version, "files": entries}
            (stage / "plan.json").write_text(json.dumps(plan, ensure_ascii=True), encoding="utf-8")
            helper = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[3])) / "update_helper.ps1"
            if not helper.is_file():
                helper = Path(__file__).resolve().parents[3] / "packaging" / "update_helper.ps1"
            shutil.copyfile(helper, stage / "update_helper.ps1")
            with self._lock:
                self._stage = stage
                self._status = {
                    "state": "ready", "changed": count, "bytes": downloaded,
                    "message": "Обновление подготовлено.",
                }
        except Exception as exc:
            if stage is not None and self._stage_factory is _secure_stage:
                shutil.rmtree(stage, ignore_errors=True)
            with self._lock:
                self._status = {
                    "state": "error", "changed": 0, "bytes": 0,
                    "message": f"{exc}. Для установки вручную нажмите «Скачать» (ZIP).",
                }

    def apply(self) -> dict[str, Any]:
        """Запускает помощник и ждёт подтверждение готовности к замене."""
        with self._lock:
            if self._status["state"] != "ready" or self._stage is None:
                raise RuntimeError("Обновление не подготовлено")
            stage = self._stage
            self._status["state"] = "applying"
        try:
            executable = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            process = subprocess.Popen(
                [str(executable), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-File", str(stage / "update_helper.ps1"), "-Stage", str(stage), "-ParentPid", str(os.getpid())],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if (stage / "ready").is_file():
                    return self.status()
                if process.poll() is not None:
                    raise RuntimeError(f"Помощник обновления завершился с кодом {process.returncode}")
                time.sleep(0.1)
            process.terminate()
            raise RuntimeError("Помощник обновления не подтвердил готовность")
        except Exception as exc:
            with self._lock:
                self._status["state"] = "error"
                self._status["message"] = str(exc)
            raise
