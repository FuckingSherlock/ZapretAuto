"""Восстановление после прерывания обновления: packaging/update_helper.ps1.

Каждый тест поднимает синтетическую «установку» и каталог этапа во временном
каталоге; ProgramData подменяется на tmp через окружение дочернего процесса
PowerShell. Проверки идут по контракту скрипта:

- успешное применение (замена файлов, бэкапы, журнал, complete, перезапуск);
- прерывание после замены файла (журнал + бэкап на месте) — откат;
- RecoverOnly: откат без перезапуска, чужой ExpectedRoot — no-op,
  без ExpectedRoot — ничего не трогает;
- повторный запуск после успеха — чистое повторное применение;
- сохранность пользовательских данных (config.toml, data/orch.sqlite).

Get-Acl / Start-Process / Get-Process замоканы функциями-обёртками в памяти
процесса PowerShell: сам update_helper.ps1 не модифицируется, реальные ACL
не читаются, ни одно приложение (включая ZapretAuto.exe) не запускается —
«перезапуск» фиксируется моком Start-Process в лог-файл.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HELPER = REPO_ROOT / "packaging" / "update_helper.ps1"

pytestmark = [
    pytest.mark.skipif(sys.platform != "win32", reason="хелпер обновления — Windows PowerShell"),
    pytest.mark.skipif(not HELPER.is_file(), reason="packaging/update_helper.ps1 не найден"),
]

BACKEND = "ZapretAuto.Backend.exe"
VERSION = "_runtime/version.txt"

OLD_BACKEND = b"old-backend-bin"
NEW_BACKEND = b"new-backend-bin"
OLD_VERSION = b"1.0.0-r1"
NEW_VERSION = b"1.0.1-r1"
USER_CONFIG = b"user-config-do-not-touch"
USER_DB = b"learned-data-do-not-touch"

# Моки живут только в памяти обёртки запуска; скрипт остаётся нетронутым.
MOCK_GET_ACL = """
function Get-Acl {
    param([string]$LiteralPath)
    [pscustomobject]@{
        AreAccessRulesProtected = $true
        Owner = [Security.Principal.NTAccount]::new('NT AUTHORITY', 'SYSTEM')
        Access = @()
    }
}
"""

MOCK_START_PROCESS = """
function Start-Process {
    param([string]$FilePath, [string]$WorkingDirectory, [string]$WindowStyle)
    [IO.File]::AppendAllText($mockStartLog, $FilePath + [char]9 + $WorkingDirectory + [char]10)
}
"""

MOCK_GET_PROCESS = """
function Get-Process {
    param([int]$Id)
    $fake = [pscustomobject]::new()
    $fake | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value { param([int]$milliseconds) $true }
    $fake
}
"""


def ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def make_root(base: Path) -> Path:
    root = base / "update-install"
    root.mkdir()
    (root / "ZapretAuto.exe").write_bytes(b"MZ-stub")
    (root / BACKEND).write_bytes(OLD_BACKEND)
    (root / "_runtime").mkdir()
    (root / "_runtime" / "version.txt").write_bytes(OLD_VERSION)
    (root / "config.toml").write_bytes(USER_CONFIG)
    (root / "data").mkdir()
    (root / "data" / "orch.sqlite").write_bytes(USER_DB)
    return root


def make_stage(base: Path, root: Path, files: dict[str, bytes]) -> Path:
    stage = base / ("ZapretAuto-update-" + uuid.uuid4().hex)
    (stage / "files").mkdir(parents=True)
    entries = []
    for relative, content in files.items():
        digest = hashlib.sha256(content).hexdigest()
        (stage / "files" / digest).write_bytes(content)
        entries.append({"path": relative, "sha256": digest, "size": len(content)})
    (stage / "plan.json").write_text(
        json.dumps({"root": str(root), "files": entries}), encoding="utf-8"
    )
    return stage


def simulate_interrupted_apply(stage: Path, root: Path) -> None:
    """Состояние «хелпер убит после замены первого файла».

    В журнале одна запись: бэкап старого backend лежит в backup/0,
    сам target уже заменён на новый, второй файл манифеста не тронут.
    """
    backup = stage / "backup" / "0"
    backup.parent.mkdir()
    backup.write_bytes(OLD_BACKEND)
    (root / BACKEND).write_bytes(NEW_BACKEND)
    (stage / "journal.json").write_text(
        json.dumps([{"path": BACKEND, "existed": True, "backup": str(backup)}]),
        encoding="utf-8",
    )


def run_helper(
    stage: Path,
    *,
    recover_only: bool = False,
    expected_root: Path | None = None,
    timeout: int = 90,
):
    """Запуск хелпера в PowerShell с моками в памяти -Command-обёртки.

    Возвращает (CompletedProcess, путь к логу мока Start-Process).
    ProgramData указывает на родителя stage, поэтому валидация каталога
    этапа проходит без правки реальной системы.
    """
    if shutil.which("powershell.exe") is None:
        pytest.skip("powershell.exe недоступен")
    log = stage.parent / (stage.name + ".restarts." + uuid.uuid4().hex[:8] + ".log")
    command = "& " + ps_quote(str(HELPER)) + " -Stage " + ps_quote(str(stage))
    if recover_only:
        command += " -RecoverOnly"
        if expected_root is not None:
            command += " -ExpectedRoot " + ps_quote(str(expected_root))
    else:
        command += " -ParentPid 4242"
    wrapper = (
        "$global:mockStartLog = " + ps_quote(str(log))
        + MOCK_GET_ACL
        + MOCK_START_PROCESS
        + MOCK_GET_PROCESS
        + command
        + "\n"
    )
    result = subprocess.run(
        [
            "powershell.exe", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-Command", wrapper,
        ],
        env=dict(os.environ, ProgramData=str(stage.parent)),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return result, log


def start_calls(log: Path) -> list[tuple[str, str]]:
    if not log.exists():
        return []
    calls = []
    for line in log.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        file_path, _, workdir = line.partition("\t")
        calls.append((file_path, workdir))
    return calls


def assert_user_data_intact(root: Path) -> None:
    assert (root / "config.toml").read_bytes() == USER_CONFIG
    assert (root / "data" / "orch.sqlite").read_bytes() == USER_DB


def test_apply_replaces_program_files_and_keeps_user_data(tmp_path):
    root = make_root(tmp_path)
    stage = make_stage(tmp_path, root, {BACKEND: NEW_BACKEND, VERSION: NEW_VERSION})

    result, restart_log = run_helper(stage)

    assert result.returncode == 0, (result.returncode, result.stderr)
    assert (root / BACKEND).read_bytes() == NEW_BACKEND
    assert (root / "_runtime" / "version.txt").read_bytes() == NEW_VERSION
    assert_user_data_intact(root)
    assert not (stage / "journal.json").exists()
    assert not (stage / "error.txt").exists()
    assert (stage / "complete").exists()
    assert (stage / "backup" / "0").read_bytes() == OLD_BACKEND
    assert (stage / "backup" / "1").read_bytes() == OLD_VERSION
    assert start_calls(restart_log) == [(str(root / "ZapretAuto.exe"), str(root))]


def test_rerun_after_success_applies_update_again(tmp_path):
    root = make_root(tmp_path)
    stage = make_stage(tmp_path, root, {BACKEND: NEW_BACKEND, VERSION: NEW_VERSION})
    first, first_log = run_helper(stage)
    assert first.returncode == 0, first.stderr
    assert start_calls(first_log) == [(str(root / "ZapretAuto.exe"), str(root))]

    result, restart_log = run_helper(stage)

    assert result.returncode == 0, (result.returncode, result.stderr)
    assert (root / BACKEND).read_bytes() == NEW_BACKEND
    assert (root / "_runtime" / "version.txt").read_bytes() == NEW_VERSION
    assert_user_data_intact(root)
    assert not (stage / "journal.json").exists()
    assert (stage / "complete").exists()
    assert start_calls(restart_log) == [(str(root / "ZapretAuto.exe"), str(root))]


def test_recover_only_without_journal_exits_cleanly(tmp_path):
    root = make_root(tmp_path)
    stage = make_stage(tmp_path, root, {BACKEND: NEW_BACKEND})

    result, restart_log = run_helper(stage, recover_only=True, expected_root=root)

    assert result.returncode == 0, (result.returncode, result.stderr)
    assert (root / BACKEND).read_bytes() == OLD_BACKEND
    assert not (stage / "journal.json").exists()
    assert not (stage / "error.txt").exists()
    assert start_calls(restart_log) == []
    assert_user_data_intact(root)


def test_interrupted_apply_rolls_back_and_signals_failure(tmp_path):
    root = make_root(tmp_path)
    stage = make_stage(tmp_path, root, {BACKEND: NEW_BACKEND, VERSION: NEW_VERSION})
    simulate_interrupted_apply(stage, root)

    result, restart_log = run_helper(stage)

    assert result.returncode != 0
    assert (root / BACKEND).read_bytes() == OLD_BACKEND
    assert (root / "_runtime" / "version.txt").read_bytes() == OLD_VERSION
    assert not (stage / "journal.json").exists()
    assert (stage / "ready").exists()
    assert (stage / "error.txt").exists()
    assert (stage / "error.txt").read_text(encoding="utf-8").strip()
    assert start_calls(restart_log) == [(str(root / "ZapretAuto.exe"), str(root))]
    assert_user_data_intact(root)


def test_recover_only_rolls_back_without_restart(tmp_path):
    root = make_root(tmp_path)
    stage = make_stage(tmp_path, root, {BACKEND: NEW_BACKEND, VERSION: NEW_VERSION})
    simulate_interrupted_apply(stage, root)

    result, restart_log = run_helper(stage, recover_only=True, expected_root=root)

    assert result.returncode == 0, (result.returncode, result.stderr)
    assert (root / BACKEND).read_bytes() == OLD_BACKEND
    assert (root / "_runtime" / "version.txt").read_bytes() == OLD_VERSION
    assert not (stage / "journal.json").exists()
    assert not (stage / "ready").exists()
    assert (stage / "error.txt").exists()
    assert start_calls(restart_log) == []
    assert_user_data_intact(root)


def test_recover_only_with_different_expected_root_changes_nothing(tmp_path):
    root = make_root(tmp_path)
    stage = make_stage(tmp_path, root, {BACKEND: NEW_BACKEND, VERSION: NEW_VERSION})
    simulate_interrupted_apply(stage, root)
    other_root = tmp_path / "other-install"

    result, restart_log = run_helper(stage, recover_only=True, expected_root=other_root)

    assert result.returncode == 0, (result.returncode, result.stderr)
    assert (stage / "journal.json").exists()
    assert (root / BACKEND).read_bytes() == NEW_BACKEND
    assert not (stage / "error.txt").exists()
    assert not (stage / "ready").exists()
    assert start_calls(restart_log) == []
    assert_user_data_intact(root)


def test_recover_only_without_expected_root_changes_nothing(tmp_path):
    root = make_root(tmp_path)
    stage = make_stage(tmp_path, root, {BACKEND: NEW_BACKEND, VERSION: NEW_VERSION})
    simulate_interrupted_apply(stage, root)

    result, restart_log = run_helper(stage, recover_only=True)

    assert result.returncode != 0
    assert (stage / "journal.json").exists()
    assert (root / BACKEND).read_bytes() == NEW_BACKEND
    assert "ExpectedRoot" in result.stderr
    assert not (stage / "lock").exists()
    assert start_calls(restart_log) == []
    assert_user_data_intact(root)


def test_full_cycle_recover_then_apply(tmp_path):
    root = make_root(tmp_path)
    stage = make_stage(tmp_path, root, {BACKEND: NEW_BACKEND, VERSION: NEW_VERSION})
    simulate_interrupted_apply(stage, root)

    recovered, recover_log = run_helper(stage, recover_only=True, expected_root=root)
    assert recovered.returncode == 0, recovered.stderr
    assert (root / BACKEND).read_bytes() == OLD_BACKEND
    assert not (stage / "journal.json").exists()
    assert start_calls(recover_log) == []

    applied, restart_log = run_helper(stage)
    assert applied.returncode == 0, (applied.returncode, applied.stderr)
    assert (root / BACKEND).read_bytes() == NEW_BACKEND
    assert (root / "_runtime" / "version.txt").read_bytes() == NEW_VERSION
    assert not (stage / "journal.json").exists()
    assert (stage / "complete").exists()
    assert start_calls(restart_log) == [(str(root / "ZapretAuto.exe"), str(root))]
    assert_user_data_intact(root)


def test_apply_rejects_manifest_with_user_data_path(tmp_path):
    root = make_root(tmp_path)
    stage = make_stage(tmp_path, root, {BACKEND: NEW_BACKEND})
    plan = json.loads((stage / "plan.json").read_text(encoding="utf-8"))
    digest = hashlib.sha256(b"user-data-payload").hexdigest()
    (stage / "files" / digest).write_bytes(b"user-data-payload")
    plan["files"].append({"path": "config.toml", "sha256": digest, "size": len(b"user-data-payload")})
    (stage / "plan.json").write_text(json.dumps(plan), encoding="utf-8")

    result, restart_log = run_helper(stage)

    assert result.returncode != 0
    assert (root / BACKEND).read_bytes() == OLD_BACKEND
    assert_user_data_intact(root)
    assert not (stage / "ready").exists()
    assert not (stage / "backup").exists()
    assert not (stage / "complete").exists()
    assert (stage / "error.txt").exists()
    assert start_calls(restart_log) == []


def test_v2_prepare_apply_and_recover_obsolete_file(tmp_path):
    """Настоящий план v2 и хелпер, без запуска установленного приложения."""
    from orch.service.delta_update import DeltaUpdater
    from orch.service.update_pack import INDEX_PATH, write_pack

    root = make_root(tmp_path)
    obsolete = root / "_runtime/old.dll"
    obsolete.write_bytes(b"old-runtime")
    write_pack(tmp_path / "old-assets", root, OLD_VERSION.decode())
    staged = tmp_path / "next"
    (staged / "_runtime").mkdir(parents=True)
    (staged / BACKEND).write_bytes(NEW_BACKEND)
    (staged / VERSION).write_bytes(b"1.0.1")
    assets = tmp_path / "assets"
    write_pack(assets, staged, "1.0.1")
    stage = tmp_path / ("ZapretAuto-update-" + uuid.uuid4().hex)
    stage.mkdir()

    class Checker:
        def status(self):
            return {"state": "available", "latest_version": "v1.0.1"}

    updater = DeltaUpdater(
        "FuckingSherlock/ZapretAuto", root, Checker(), stage_factory=lambda: stage,
        download=lambda url, limit: (assets / url.split("/")[-1]).read_bytes(),
        download_range=lambda url, start, size, total: (assets / url.split("/")[-1]).read_bytes()[start:start+size],
    )
    updater._prepare()
    assert updater.status()["state"] == "ready", updater.status()
    result, log = run_helper(stage)
    assert result.returncode == 0, result.stderr
    assert (root / BACKEND).read_bytes() == NEW_BACKEND
    assert (root / VERSION).read_bytes() == b"1.0.1"
    assert (root / INDEX_PATH).read_bytes() == (staged / INDEX_PATH).read_bytes()
    assert not obsolete.exists()
    assert start_calls(log) == [(str(root / "ZapretAuto.exe"), str(root))]
    assert_user_data_intact(root)

    # Восстановление после прерывания сразу после удаления, по тому же формату журнала.
    recovery = make_stage(tmp_path, root, {})
    backup = recovery / "backup/0"
    backup.parent.mkdir()
    backup.write_bytes(b"old-runtime")
    (recovery / "journal.json").write_text(json.dumps([
        {"path": "_runtime/old.dll", "existed": True, "backup": str(backup)}
    ]), encoding="utf-8")
    result, log = run_helper(recovery, recover_only=True, expected_root=root)
    assert result.returncode == 0, result.stderr
    assert obsolete.read_bytes() == b"old-runtime"
    assert not start_calls(log)
    assert_user_data_intact(root)


@pytest.mark.parametrize("relative", ["_runtime/modified.dll", BACKEND, VERSION])
def test_delete_rechecks_ownership_and_hash_before_shutdown(tmp_path, relative):
    root = make_root(tmp_path)
    if relative == "_runtime/modified.dll":
        (root / relative).write_bytes(b"old")
    stage = make_stage(tmp_path, root, {relative: (root / relative).read_bytes()})
    plan_path = stage / "plan.json"
    plan = json.loads(plan_path.read_text())
    plan["files"][0]["delete"] = True
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    if relative == "_runtime/modified.dll":
        (root / relative).write_bytes(b"new")
    before = (root / relative).read_bytes()
    result, log = run_helper(stage)
    assert result.returncode != 0
    assert not (stage / "ready").exists()
    assert (root / relative).read_bytes() == before
    assert not start_calls(log)
    assert_user_data_intact(root)
