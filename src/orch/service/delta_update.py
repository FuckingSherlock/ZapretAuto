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
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

_REPOSITORY = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9._-]{1,100}")
_TAG = re.compile(r"v?(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
_HASH = re.compile(r"[0-9a-f]{64}")
_RESERVED = re.compile(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$")
_ALLOWED_HOSTS = {"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
_MAX_MANIFEST = 8 * 1024 * 1024
_MAX_COMPONENT = 512 * 1024 * 1024
_MAX_FILES = 20000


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


def _valid_path(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 1024 or "\\" in value:
        raise ValueError("Некорректный путь в манифесте")
    parts = value.split("/")
    if any(not part or part in {".", ".."} or part.endswith((" ", ".")) or _RESERVED.fullmatch(part)
           or any(ord(char) < 32 or char in ':*?"<>|' for char in part) for part in parts):
        raise ValueError("Недопустимое имя файла в манифесте")
    if value != "ZapretAuto.Backend.exe" and not (parts[0] == "_runtime" and len(parts) > 1):
        raise ValueError("Путь компонента вне каталога приложения")
    return value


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


def _matches(root: Path, item: dict[str, Any]) -> bool:
    path = root
    for part in PurePosixPath(item["path"]).parts:
        path = path / part
        if path.is_symlink() or (path.exists() and getattr(path.lstat(), "st_file_attributes", 0) & 0x400):
            raise ValueError("Ссылка в пути компонента")
    try:
        if not path.is_file() or path.stat().st_size != item["size"]:
            return False
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == item["sha256"]
    except FileNotFoundError:
        return False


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
        stage_factory: Callable[[], Path] | None = None,
    ) -> None:
        self.repository = repository
        self.root = Path(root)
        self.checker = checker
        self._download = download or _download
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
            if self._status["state"] in {"downloading", "applying"}:
                return self._status.copy()
            self._status = {"state": "downloading", "changed": 0, "bytes": 0, "message": None}
            threading.Thread(target=self._prepare, name="orch-delta-update", daemon=True).start()
            return self._status.copy()

    def _prepare(self) -> None:
        try:
            snapshot = self.checker.status()
            tag = snapshot.get("latest_version")
            if (not _REPOSITORY.fullmatch(self.repository)
                    or snapshot.get("state") != "available"
                    or not isinstance(tag, str) or not _TAG.fullmatch(tag)):
                raise ValueError("Нет доступного проверенного релиза")
            base = f"https://github.com/{self.repository}/releases/download/{tag}/"
            items = _manifest(self._download(base + "ZapretAuto-manifest.json", _MAX_MANIFEST), tag.removeprefix("v"))
            changed = [item for item in items if not _matches(self.root, item)]
            stage = self._stage_factory()
            files_dir = stage / "files"
            files_dir.mkdir()
            assets: set[str] = set()
            downloaded = 0
            for item in changed:
                digest = item["sha256"]
                if digest in assets:
                    continue
                archive = self._download(base + item["asset"], _MAX_COMPONENT)
                downloaded += len(archive)
                with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
                    members = bundle.infolist()
                    if len(members) != 1 or members[0].filename != "content" or members[0].file_size != item["size"]:
                        raise ValueError("Некорректный архив компонента")
                    content = bundle.read(members[0])
                if hashlib.sha256(content).hexdigest() != digest:
                    raise ValueError("Контрольная сумма компонента не совпадает")
                (files_dir / digest).write_bytes(content)
                assets.add(digest)
            plan = {"root": str(self.root.resolve()), "version": tag.removeprefix("v"), "files": changed}
            (stage / "plan.json").write_text(json.dumps(plan, ensure_ascii=True), encoding="utf-8")
            helper = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[3])) / "update_helper.ps1"
            if not helper.is_file():
                helper = Path(__file__).resolve().parents[3] / "packaging" / "update_helper.ps1"
            shutil.copyfile(helper, stage / "update_helper.ps1")
            with self._lock:
                self._stage = stage
                self._status = {
                    "state": "ready", "changed": len(changed), "bytes": downloaded,
                    "message": "Обновление подготовлено.",
                }
        except Exception as exc:
            with self._lock:
                self._status = {"state": "error", "changed": 0, "bytes": 0, "message": str(exc)}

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
