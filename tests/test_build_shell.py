"""Verify the shell build pipeline without installing or running software."""
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "present,skip,fail,expected",
    [
        (False, False, False, ["npm ci", "node node_modules/electron/install.js", "npm run build"]),
        (False, False, True, ["npm ci", "node node_modules/electron/install.js"]),
        (True, False, False, ["npm run build"]),
        (False, True, False, ["npm run build"]),
    ],
)
def test_shell_bootstrap(monkeypatch, tmp_path, present, skip, fail, expected):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import build_shell

    root = tmp_path / "shell"
    unpacked = root / "dist-electron/win-unpacked"
    (unpacked / "resources").mkdir(parents=True)
    (unpacked / "resources/app.asar").touch()
    artifact = unpacked / "ZapretAuto.UI.exe"
    artifact.touch()
    if present:
        exe = root / "node_modules/electron/dist/electron.exe"
        exe.parent.mkdir(parents=True)
        exe.touch()
    calls = []

    def fake_run(command, cwd):
        assert cwd == root
        calls.append(command)
        return 1 if fail and command.startswith("node ") else 0

    monkeypatch.setattr(build_shell, "SHELL_DIR", root)
    monkeypatch.setattr(build_shell, "UNPACKED", unpacked)
    monkeypatch.setattr(build_shell, "ARTIFACT", artifact)
    monkeypatch.setattr(build_shell, "_run", fake_run)
    assert build_shell.build_shell(skip_install=skip) == int(fail)
    assert calls == expected
