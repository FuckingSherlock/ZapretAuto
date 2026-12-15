#!/usr/bin/env python3
"""Сборка Electron-оболочки ZapretAuto для включения в комплект приложения.

Использование (из корня репо):
    uv run python scripts/build_shell.py [--skip-install] [--check-only]

Результат сборки: shell/dist-electron/win-unpacked/. Итоговый комплект
в dist/ публикует scripts/build_exe.py.
"""

from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
SHELL_DIR = PROJECT / "shell"
# dir-таргет electron-builder: распакованное дерево, не одиночный exe.
UNPACKED = SHELL_DIR / "dist-electron" / "win-unpacked"
ARTIFACT = UNPACKED / "ZapretAuto.UI.exe"


def _run(command: str, cwd: Path) -> int:
    """Запуск команды через shell: npm в Windows — это .cmd-шейм."""
    print(f"[build_shell] {command} (cwd={cwd})")
    return subprocess.run(command, cwd=cwd, shell=True).returncode


def _sha256(path: Path) -> str:
    """sha256-хеш файла."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build_shell(skip_install: bool = False) -> int:
    """Сборка директивой electron-builder --win dir из shell/package.json."""
    has_modules = (SHELL_DIR / "node_modules").is_dir()
    if not skip_install and not has_modules:
        rc = _run("npm ci", SHELL_DIR)
        if rc != 0:
            print(f"npm ci завершился с кодом {rc}", file=sys.stderr)
            return 1
    if skip_install and not has_modules:
        print("--skip-install: node_modules нет, пробую собрать как есть", file=sys.stderr)

    # Electron 45 no longer downloads its runtime during npm ci. Use the
    # installer from the locked dependency, not an unpinned global npx command.
    if not skip_install and not (SHELL_DIR / "node_modules/electron/dist/electron.exe").is_file():
        rc = _run("node node_modules/electron/install.js", SHELL_DIR)
        if rc != 0:
            print(f"Electron installer exited with code {rc}", file=sys.stderr)
            return 1

    rc = _run("npm run build", SHELL_DIR)
    if rc != 0:
        print(f"npm run build завершился с кодом {rc}", file=sys.stderr)
        return 1

    if not ARTIFACT.is_file():
        print(f"Артефакт не найден: {ARTIFACT}", file=sys.stderr)
        return 1
    if not (UNPACKED / "resources" / "app.asar").is_file():
        print(f"В артефакте нет resources/app.asar: {UNPACKED}", file=sys.stderr)
        return 1

    print(f"[build_shell] {ARTIFACT} ({ARTIFACT.stat().st_size} байт)")
    return 0


def check_only() -> int:
    """Smoke готового артефакта: ``win-unpacked/ZapretAuto.UI.exe --smoke``.

    Итог — код выхода smoke-запуска (0 — прошёл), sha256/size печатаются
    для журнала.
    """
    if not ARTIFACT.is_file():
        print(f"check-only: не найден {ARTIFACT}", file=sys.stderr)
        return 1
    if not (UNPACKED / "resources" / "app.asar").is_file():
        print(f"check-only: в артефакте нет resources/app.asar: {UNPACKED}", file=sys.stderr)
        return 1
    print(
        f"check-only: artifact sha256={_sha256(ARTIFACT)} "
        f"size={ARTIFACT.stat().st_size}"
    )
    print(
        "ВНИМАНИЕ: exe собран с requireAdministrator — smoke-запрос покажет "
        "UAC; запускай скрипт из повышенной консоли"
    )
    print(f"check-only: smoke {ARTIFACT} --smoke")
    return subprocess.run([str(ARTIFACT), "--smoke"], cwd=str(UNPACKED)).returncode


def main() -> int:
    """Точка входа CLI."""
    parser = argparse.ArgumentParser(
        description="Сборка Electron-оболочки ZapretAuto (electron-builder, dir-таргет)"
    )
    parser.add_argument(
        "--skip-install",
        action="store_true",
        help="не запускать npm ci (node_modules уже должен быть)",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="запустить smoke готового dist-electron/win-unpacked/ZapretAuto.UI.exe",
    )
    args = parser.parse_args()
    if args.check_only:
        return check_only()
    return build_shell(skip_install=args.skip_install)


if __name__ == "__main__":
    raise SystemExit(main())
