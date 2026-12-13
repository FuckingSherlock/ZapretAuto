"""Синтетика режима [gui] shell и супервизора Electron-оболочки.

Без Qt, без движка, без реального Electron: ``run_shell`` гоняется на
фейк-процессе (``python -c`` пишет свой pid в файл и спит), остановка —
через ``threading.Event``, убийство фейка — psutil. Шторм-пауза и
backoff урезаны параметрами, реальных 30 c в тестах нет.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import psutil

from conftest import SESSION_TMP
from orch.infra.config import load_config
from orch.infra.shell_supervisor import resolve_shell_command, run_shell

API_URL = "http://127.0.0.1:8790/"


def _fake_shell_command(
    pid_file: Path,
    url_file: Path | None = None,
    marker_file: Path | None = None,
) -> list[str]:
    """Фейк-оболочка: пишет pid (и ORCH_API_URL / ORCH_SHELL_FROM_DAEMON) в файлы и спит 60 c."""
    code = "import os, time\n"
    code += f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
    if url_file is not None:
        code += f"open({str(url_file)!r}, 'w').write(os.environ.get('ORCH_API_URL', ''))\n"
    if marker_file is not None:
        # '<unset>' — чтобы «нет в env» не путалось с пустой строкой
        code += f"open({str(marker_file)!r}, 'w').write(os.environ.get('ORCH_SHELL_FROM_DAEMON', '<unset>'))\n"
    code += "time.sleep(60)\n"
    return [sys.executable, "-c", code]


def _wait_pid(pid_file: Path, not_pid: int | None = None, timeout: float = 10.0) -> int:
    """Ждёт живой pid в файле (не equal ``not_pid``) — иначе AssertionError."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            time.sleep(0.02)
            continue
        if pid != not_pid and psutil.pid_exists(pid):
            return pid
        time.sleep(0.02)
    raise AssertionError(f"живой pid в {pid_file} не появился за {timeout} c")


def _wait_log(logs: list[str], needle: str, timeout: float = 5.0) -> None:
    """Ждёт появления ``needle`` хотя бы в одном сообщении лога."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if any(needle in message for message in logs):
            return
        time.sleep(0.02)
    raise AssertionError(f"в логе нет «{needle}» за {timeout} c: {logs}")


def _wait_env_file(path: Path, timeout: float = 10.0) -> str:
    """Ждёт непустой файл со значением env от фейк-оболочки; возвращает содержимое."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        if text:
            return text
        time.sleep(0.02)
    raise AssertionError(f"файл {path} не заполнен за {timeout} c")


def _run_supervisor(
    stop_event: threading.Event,
    command: list[str],
    logs: list[str],
    *,
    api_url: str = API_URL,
    **kwargs: float,
) -> tuple[threading.Thread, dict]:
    """run_shell в фоновом треде; результат — в ``result['code']``."""
    result: dict = {}
    defaults: dict = {"poll": 0.05, "backoff": (0.05,)}
    defaults.update(kwargs)

    def _target() -> None:
        result["code"] = run_shell(
            stop_event, api_url, command=command, log=logs.append, **defaults
        )

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    return thread, result


class TestResolveShellCommand:
    def test_dev_default_points_to_electron_cmd(self):
        command, cwd = resolve_shell_command("")
        assert command[0].endswith("electron.cmd")
        assert command[1] == "."
        assert cwd == SESSION_TMP / "shell"

    def test_explicit_shell_exe_wins(self):
        assert resolve_shell_command("X:/dir/Shell.exe") == (["X:/dir/Shell.exe"], None)


def _fake_frozen_daemon_dir(monkeypatch, tmp_path: Path) -> Path:
    """Каталог фейкового frozen-демона: sys.frozen=True, sys.executable -> <tmp>/daemon/ZapretDaemon.exe."""
    daemon_dir = tmp_path / "daemon"
    daemon_dir.mkdir()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(daemon_dir / "ZapretDaemon.exe"))
    return daemon_dir


def _daemon_exe_dir(daemon_dir: Path) -> Path:
    """Каталог демона так, как его видит resolve_shell_command (после .resolve())."""
    return Path(str(daemon_dir / "ZapretDaemon.exe")).resolve().parent


class TestResolveShellCommandFrozen:
    """Frozen-ветка: комплектная оболочка и совместимость со старой укладкой."""

    def test_packaged_ui_takes_precedence_after_explicit_override(self, monkeypatch, tmp_path):
        daemon_dir = _fake_frozen_daemon_dir(monkeypatch, tmp_path)
        runtime = daemon_dir / "_runtime"
        monkeypatch.setattr(sys, "_MEIPASS", str(runtime), raising=False)
        packaged = runtime / "shell" / "ZapretAuto.UI.exe"
        legacy = daemon_dir / "ZapretShell" / "ZapretShell.exe"
        for candidate in (packaged, legacy):
            candidate.parent.mkdir(parents=True)
            candidate.write_bytes(b"MZ-stub")

        assert resolve_shell_command("") == ([str(packaged.resolve())], None)
        override = str(tmp_path / "Custom UI.exe")
        assert resolve_shell_command(override) == ([override], None)

    def test_dir_layout_preferred_when_both_exist(self, monkeypatch, tmp_path):
        daemon_dir = _fake_frozen_daemon_dir(monkeypatch, tmp_path)
        unpacked = daemon_dir / "ZapretShell" / "ZapretShell.exe"
        unpacked.parent.mkdir(parents=True)
        unpacked.write_bytes(b"MZ-stub-dir")
        (daemon_dir / "ZapretShell.exe").write_bytes(b"MZ-stub-flat")

        command, cwd = resolve_shell_command("")

        assert command == [str(_daemon_exe_dir(daemon_dir) / "ZapretShell" / "ZapretShell.exe")]
        assert cwd is None

    def test_only_dir_layout(self, monkeypatch, tmp_path):
        daemon_dir = _fake_frozen_daemon_dir(monkeypatch, tmp_path)
        unpacked = daemon_dir / "ZapretShell" / "ZapretShell.exe"
        unpacked.parent.mkdir(parents=True)
        unpacked.write_bytes(b"MZ-stub-dir")

        command, cwd = resolve_shell_command("")

        assert command == [str(_daemon_exe_dir(daemon_dir) / "ZapretShell" / "ZapretShell.exe")]
        assert cwd is None

    def test_only_flat_falls_back_to_flat(self, monkeypatch, tmp_path):
        # Старое поведение: плоский ZapretShell.exe рядом с демоном, без dir-укладки
        daemon_dir = _fake_frozen_daemon_dir(monkeypatch, tmp_path)
        (daemon_dir / "ZapretShell.exe").write_bytes(b"MZ-stub-flat")

        command, cwd = resolve_shell_command("")

        assert command == [str(_daemon_exe_dir(daemon_dir) / "ZapretShell.exe")]
        assert cwd is None

    def test_explicit_shell_exe_beats_dir_layout(self, monkeypatch, tmp_path):
        # shell_exe из конфига приоритетнее обеих frozen-укладок
        daemon_dir = _fake_frozen_daemon_dir(monkeypatch, tmp_path)
        unpacked = daemon_dir / "ZapretShell" / "ZapretShell.exe"
        unpacked.parent.mkdir(parents=True)
        unpacked.write_bytes(b"MZ-stub-dir")

        assert resolve_shell_command("X:/dir/Shell.exe") == (["X:/dir/Shell.exe"], None)


class TestRunShell:
    def test_stop_event_kills_process_and_returns_zero(self, tmp_path):
        pid_file = tmp_path / "shell.pid"
        url_file = tmp_path / "shell.url"
        logs: list[str] = []
        stop_event = threading.Event()
        thread, result = _run_supervisor(
            stop_event, _fake_shell_command(pid_file, url_file), logs
        )

        pid = _wait_pid(pid_file)
        assert url_file.read_text(encoding="utf-8") == API_URL  # env ORCH_API_URL

        stop_event.set()
        thread.join(timeout=10.0)
        assert not thread.is_alive(), "run_shell не вернулся после stop_event"
        assert result["code"] == 0
        assert not psutil.pid_exists(pid), "фейк-оболочка жива после остановки"
        assert any("остановлена демоном" in message for message in logs)

    def test_restarts_shell_after_child_death(self, tmp_path):
        pid_file = tmp_path / "shell.pid"
        url_file = tmp_path / "shell.url"
        marker_file = tmp_path / "shell.marker"
        logs: list[str] = []
        stop_event = threading.Event()
        api_url = "http://127.0.0.1:49152/"
        thread, result = _run_supervisor(
            stop_event, _fake_shell_command(pid_file, url_file, marker_file), logs, api_url=api_url
        )
        try:
            pid1 = _wait_pid(pid_file)
            assert _wait_env_file(url_file) == api_url
            assert _wait_env_file(marker_file) == "1"
            url_file.unlink()
            marker_file.unlink()
            psutil.Process(pid1).kill()
            psutil.Process(pid1).wait(timeout=5.0)

            pid2 = _wait_pid(pid_file, not_pid=pid1)
            assert _wait_env_file(url_file) == api_url
            assert _wait_env_file(marker_file) == "1"
            assert thread.is_alive()
        finally:
            stop_event.set()
            thread.join(timeout=10.0)
        assert result["code"] == 0
        assert not psutil.pid_exists(pid2)

    def test_storm_pause_gates_third_restart(self, tmp_path):
        pid_file = tmp_path / "shell.pid"
        logs: list[str] = []
        stop_event = threading.Event()
        thread, result = _run_supervisor(
            stop_event,
            _fake_shell_command(pid_file),
            logs,
            max_restarts=1,
            restart_window=2.0,
            storm_pause=0.3,
        )

        pid1 = _wait_pid(pid_file)
        psutil.Process(pid1).kill()
        pid2 = _wait_pid(pid_file, not_pid=pid1)
        killed_at = time.monotonic()
        psutil.Process(pid2).kill()
        psutil.Process(pid2).wait(timeout=5.0)

        # Третий запуск — только после шторм-паузы: пауза в логе раньше
        # третьего «запущена». Плюс пауза реально выдержана (0.3 c, мягко).
        pid3 = _wait_pid(pid_file, not_pid=pid2, timeout=10.0)
        assert time.monotonic() - killed_at >= 0.25

        stop_event.set()
        thread.join(timeout=10.0)
        assert result["code"] == 0
        assert not psutil.pid_exists(pid3)

        launches = [i for i, m in enumerate(logs) if "запущена, pid=" in m]
        pauses = [i for i, m in enumerate(logs) if "шторм" in m]
        assert len(launches) >= 3, f"ожидались 3 запуска, лог: {logs}"
        assert pauses, f"нет записи о шторм-паузе, лог: {logs}"
        assert pauses[0] < launches[2], f"пауза не перед третьим запуском: {logs}"

    def test_missing_executable_no_exception_returns_zero(self, tmp_path):
        logs: list[str] = []
        stop_event = threading.Event()
        thread, result = _run_supervisor(
            stop_event, [str(tmp_path / "no-such-dir" / "no-such-shell.exe")], logs
        )

        _wait_log(logs, "повтор")

        stop_event.set()
        thread.join(timeout=10.0)
        assert not thread.is_alive(), "run_shell завис на несуществующем exe"
        assert result["code"] == 0


class TestRunShellDaemonMarker:
    """Маркер ORCH_SHELL_FROM_DAEMON=1: супервизор помечает порождённую им оболочку."""

    def _stop(self, stop_event, thread, result, pid):
        stop_event.set()
        thread.join(timeout=10.0)
        assert not thread.is_alive(), "run_shell не вернулся после stop_event"
        assert result["code"] == 0
        assert not psutil.pid_exists(pid), "фейк-оболочка жива после остановки"

    def test_env_contains_api_url_and_daemon_marker(self, tmp_path):
        pid_file = tmp_path / "shell.pid"
        url_file = tmp_path / "shell.url"
        marker_file = tmp_path / "shell.marker"
        logs: list[str] = []
        stop_event = threading.Event()
        thread, result = _run_supervisor(
            stop_event, _fake_shell_command(pid_file, url_file, marker_file), logs
        )

        pid = _wait_pid(pid_file)
        # env для Popen: ORCH_API_URL как раньше И ORCH_SHELL_FROM_DAEMON == "1"
        assert _wait_env_file(url_file) == API_URL
        assert _wait_env_file(marker_file) == "1"

        self._stop(stop_event, thread, result, pid)

    def test_marker_set_when_parent_env_lacks_it(self, tmp_path, monkeypatch):
        # У родителя маркера нет — в Popen он всё равно "1": супервизор ставит явно
        monkeypatch.delenv("ORCH_SHELL_FROM_DAEMON", raising=False)
        pid_file = tmp_path / "shell.pid"
        marker_file = tmp_path / "shell.marker"
        logs: list[str] = []
        stop_event = threading.Event()
        thread, result = _run_supervisor(
            stop_event, _fake_shell_command(pid_file, marker_file=marker_file), logs
        )

        pid = _wait_pid(pid_file)
        assert _wait_env_file(marker_file) == "1"

        self._stop(stop_event, thread, result, pid)

    def test_marker_overrides_inherited_value(self, tmp_path, monkeypatch):
        # Чужое унаследованное значение не протекает: всегда явная "1"
        monkeypatch.setenv("ORCH_SHELL_FROM_DAEMON", "0")
        pid_file = tmp_path / "shell.pid"
        marker_file = tmp_path / "shell.marker"
        logs: list[str] = []
        stop_event = threading.Event()
        thread, result = _run_supervisor(
            stop_event, _fake_shell_command(pid_file, marker_file=marker_file), logs
        )

        pid = _wait_pid(pid_file)
        assert _wait_env_file(marker_file) == "1"

        self._stop(stop_event, thread, result, pid)


class TestConfigGuiShell:
    def test_shell_electron_and_shell_exe_parsed(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text(
            '[gui]\nenabled = true\nshell = "electron"\nshell_exe = "X:/dir/Shell.exe"\n',
            encoding="utf-8",
        )
        cfg = load_config(config_file)
        assert cfg.gui_shell == "electron"
        assert cfg.shell_exe == "X:/dir/Shell.exe"
        assert cfg.gui_enabled is True

    def test_defaults_when_section_missing(self, tmp_path):
        cfg = load_config(tmp_path / "missing.toml")
        assert cfg.gui_shell == "qt"
        assert cfg.shell_exe == ""

    def test_invalid_value_falls_back_to_qt_with_warning(self, tmp_path, monkeypatch):
        warnings: list[tuple[str, str]] = []
        monkeypatch.setattr(
            "orch.infra.logger.log",
            lambda message, level="INFO", component=None: warnings.append((level, str(message))),
        )
        config_file = tmp_path / "config.toml"
        config_file.write_text('[gui]\nshell = "browser"\n', encoding="utf-8")

        cfg = load_config(config_file)

        assert cfg.gui_shell == "qt"
        assert any(level == "WARNING" for level, _ in warnings), f"нет WARNING: {warnings}"

    def test_none_mode_parsed(self, tmp_path):
        config_file = tmp_path / "config.toml"
        config_file.write_text('[gui]\nshell = "none"\n', encoding="utf-8")
        assert load_config(config_file).gui_shell == "none"
