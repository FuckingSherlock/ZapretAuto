#!/usr/bin/env python3
"""Сборка ZapretAuto для Windows: EXE, каталог _runtime и внешний config.toml."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
from datetime import datetime, timezone
from importlib.metadata import version as installed_version
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

PROJECT = Path(__file__).resolve().parents[1]
BUILD = PROJECT / "build" / "zapretauto"
DIST = PROJECT / "dist"
PACKAGE = DIST / "ZapretAuto"
EXE_NAME = "ZapretAuto.exe"
BACKEND_NAME = "ZapretAuto.Backend.exe"
RUNTIME_NAME = "_runtime"
SPEC = PROJECT / "ZapretOrchestrator.spec"
CONFIG_TEMPLATE = PROJECT / "config.toml"
RELEASE_ZIP = DIST / "ZapretAuto-win-x64.zip"
UPDATE_ASSETS = DIST / "update-assets"


def _git(*args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args], cwd=PROJECT, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Сборка ZapretAuto с оболочкой Electron")
    parser.add_argument(
        "--with-shell",
        action="store_true",
        help="совместимый ключ, оболочка Electron входит в каждую сборку",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="показать план сборки и выйти, ничего не собирая",
    )
    parser.add_argument(
        "--release-zip",
        action="store_true",
        help="подготовить архив для GitHub Releases",
    )
    return parser.parse_args()


def _write_build_info(exe: Path, shell_exe: Path, version: str, started: float) -> None:
    with exe.open("rb") as stream:
        sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    with shell_exe.open("rb") as stream:
        shell_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    commit = _git("rev-parse", "HEAD")
    describe = _git("describe", "--tags", "--always", "--dirty")
    dirty = bool(_git("status", "--porcelain"))
    if dirty and describe and not describe.endswith("-dirty"):
        describe += "-dirty"
    info = (
        f"product: ZapretAuto\n"
        f"version: v{version}+{describe or (commit[:7] if commit else 'unknown')}\n"
        f"built_at_utc: {datetime.now(timezone.utc).isoformat(timespec='seconds')}\n"
        f"git_commit: {commit or 'unknown'}\n"
        f"git_dirty: {dirty}\n"
        f"exe: {EXE_NAME}\n"
        f"exe_size_bytes: {exe.stat().st_size}\n"
        f"exe_sha256: {sha256}\n"
        f"shell: {RUNTIME_NAME}/shell/{shell_exe.name} sha256={shell_sha256} "
        f"size={shell_exe.stat().st_size}\n"
        f"build_seconds: {time.monotonic() - started:.1f}\n"
    )
    (DIST / "BUILD-INFO.txt").write_text(info, encoding="utf-8")
    print(info, end="")


def _stage_runtime_metadata(runtime: Path, version: str) -> None:
    (runtime / "version.txt").write_text(f"{version}\n", encoding="utf-8")
    notices = PROJECT / "packaging" / "THIRD-PARTY-NOTICES.txt"
    if notices.is_file():
        text = notices.read_text(encoding="utf-8")
        text = text.replace("{qt_version}", installed_version("PySide6-Essentials"))
        (runtime / notices.name).write_text(text, encoding="utf-8")
    licenses = PROJECT / "packaging" / "licenses"
    bundled_licenses = runtime / licenses.name
    if licenses.is_dir():
        shutil.copytree(licenses, bundled_licenses)
    python_license = Path(sys.base_prefix) / "LICENSE.txt"
    if python_license.is_file():
        bundled_licenses.mkdir(exist_ok=True)
        shutil.copy2(python_license, bundled_licenses / "Python-LICENSE.txt")


def _write_release_zip(archive: Path, staged: Path) -> None:
    """Архив с новой сборкой и исходным шаблоном конфига."""
    with ZipFile(archive, "w", compression=ZIP_DEFLATED, compresslevel=4) as bundle:
        bundle.write(staged / EXE_NAME, EXE_NAME)
        bundle.write(staged / BACKEND_NAME, BACKEND_NAME)
        bundle.write(CONFIG_TEMPLATE, CONFIG_TEMPLATE.name)
        for path in sorted((staged / RUNTIME_NAME).rglob("*")):
            if path.is_file():
                bundle.write(path, path.relative_to(staged))


def _write_update_assets(destination: Path, staged: Path, version: str) -> None:
    """Манифест поставки и архивы файлов для пофайлового обновления."""
    destination.mkdir()
    files = [staged / BACKEND_NAME]
    files.extend(path for path in sorted((staged / RUNTIME_NAME).rglob("*")) if path.is_file())
    entries = []
    assets = set()
    for path in files:
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        asset = f"file-{digest}.zip"
        entries.append({
            "path": path.relative_to(staged).as_posix(),
            "sha256": digest,
            "size": path.stat().st_size,
            "asset": asset,
        })
        if asset not in assets:
            if len(assets) >= 998:
                raise ValueError("Слишком много файлов для публикации GitHub Releases")
            with ZipFile(destination / asset, "w", compression=ZIP_DEFLATED, compresslevel=4) as bundle:
                bundle.write(path, "content")
            assets.add(asset)
    (destination / "ZapretAuto-manifest.json").write_text(
        json.dumps({"version": version, "files": entries}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _publish_update_assets(staged: Path, backup: Path) -> None:
    """Перенос готового каталога с восстановлением прежнего при ошибке."""
    if UPDATE_ASSETS.exists():
        UPDATE_ASSETS.rename(backup)
    try:
        staged.rename(UPDATE_ASSETS)
    except OSError:
        if backup.exists():
            backup.rename(UPDATE_ASSETS)
        raise


def _publish(staged: Path) -> None:
    """Замена только файлов поставки, с откатом _runtime при ошибке."""
    PACKAGE.mkdir(parents=True, exist_ok=True)
    config = PACKAGE / CONFIG_TEMPLATE.name
    if not config.exists():
        (staged / config.name).write_bytes(CONFIG_TEMPLATE.read_bytes())
        try:
            (staged / config.name).rename(config)
        except FileExistsError:
            pass

    runtime = PACKAGE / RUNTIME_NAME
    backup = staged.parent / "previous-runtime"
    staged_runtime = staged / RUNTIME_NAME
    if runtime.exists():
        runtime.rename(backup)
    names = (BACKEND_NAME, EXE_NAME)
    moved = []
    try:
        for name in names:
            target = PACKAGE / name
            if target.exists():
                target.rename(staged.parent / ("previous-" + name))
            moved.append(name)
            (staged / name).rename(target)
        staged_runtime.rename(runtime)
    except OSError:
        for name in reversed(moved):
            target = PACKAGE / name
            previous = staged.parent / ("previous-" + name)
            if target.exists():
                target.rename(staged / name)
            if previous.exists():
                previous.rename(target)
        if backup.exists():
            backup.rename(runtime)
        raise


def main() -> int:
    args = _parse_args()
    if args.dry_run:
        print("[dry-run] Electron: scripts/build_shell.py")
        print(f"[dry-run] PyInstaller: {SPEC.name}, onedir в {BUILD}")
        print(f"[dry-run] Объединение: {PACKAGE / EXE_NAME} + {RUNTIME_NAME}/shell/")
        print(f"[dry-run] Версия из pyproject.toml записывается в {RUNTIME_NAME}/version.txt")
        print("[dry-run] config.toml копируется при отсутствии, BUILD-INFO.txt пишется в dist/")
        if args.release_zip:
            print(f"[dry-run] Архив для GitHub Releases: {RELEASE_ZIP}")
            print(f"[dry-run] Манифест и архивы файлов: {UPDATE_ASSETS}")
        return 0

    from build_shell import ARTIFACT, UNPACKED, build_shell

    with (PROJECT / "pyproject.toml").open("rb") as stream:
        version = tomllib.load(stream)["project"]["version"]
    started = time.monotonic()
    shell_rc = build_shell()
    if shell_rc:
        return shell_rc

    BUILD.mkdir(parents=True, exist_ok=True)
    try:
        with TemporaryDirectory(prefix="stage-", dir=BUILD) as stage_dir:
            stage = Path(stage_dir)
            result = subprocess.run(
                [
                    sys.executable, "-m", "PyInstaller", "--noconfirm",
                    "--distpath", str(stage), "--workpath", str(BUILD / "pyinstaller"),
                    str(SPEC),
                ],
                cwd=PROJECT,
            )
            if result.returncode:
                print(f"PyInstaller завершился с кодом {result.returncode}", file=sys.stderr)
                return result.returncode

            staged = stage / PACKAGE.name
            runtime = staged / RUNTIME_NAME
            if not (staged / BACKEND_NAME).is_file() or not runtime.is_dir():
                print(f"Комплект PyInstaller не найден в {staged}", file=sys.stderr)
                return 1
            compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
            result = subprocess.run([
                str(compiler), "/nologo", "/target:winexe", "/platform:x64",
                "/reference:System.Windows.Forms.dll",
                f"/win32manifest:{PROJECT / 'packaging' / 'ZapretAutoLauncher.manifest'}",
                f"/win32icon:{PROJECT / 'assets' / 'app.ico'}",
                f"/out:{staged / EXE_NAME}",
                str(PROJECT / "packaging" / "ZapretAutoLauncher.cs"),
            ], cwd=PROJECT)
            if result.returncode:
                print(f"Сборка запускающего файла завершилась с кодом {result.returncode}", file=sys.stderr)
                return result.returncode
            shutil.copytree(UNPACKED, runtime / "shell")
            _stage_runtime_metadata(runtime, version)
            archive = stage / RELEASE_ZIP.name
            if args.release_zip:
                _write_release_zip(archive, staged)
                _write_update_assets(stage / "update-assets", staged, version)
            _publish(staged)
            _write_build_info(
                PACKAGE / EXE_NAME, PACKAGE / RUNTIME_NAME / "shell" / ARTIFACT.name,
                version, started,
            )
            if args.release_zip:
                archive.replace(RELEASE_ZIP)
                _publish_update_assets(stage / "update-assets", stage / "previous-update-assets")
                print(f"Архив: {RELEASE_ZIP}")
                print(f"Файлы обновления: {UPDATE_ASSETS}")
    except (OSError, ValueError) as exc:
        print(f"Ошибка упаковки ZapretAuto: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
