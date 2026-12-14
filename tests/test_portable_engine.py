"""Portable Windows setup, no process launch, network, driver or elevation."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from orch import app
from orch.infra import config, engine_workspace, layout


@pytest.mark.parametrize("line", [None, "", 'zapret_root = ""', 'zapret_root = "  "'])
def test_fresh_bundle_uses_application_root(tmp_path, monkeypatch, line):
    root = tmp_path / "Приложение с пробелами"
    root.mkdir()
    monkeypatch.setenv("ORCH_PROJECT_ROOT", str(root))
    monkeypatch.chdir(tmp_path)
    if line is not None:
        (root / "config.toml").write_text(line, encoding="utf-8")
    assert Path(app.load_config()["zapret_root"]) == root / "_runtime/engine"
    assert not (root / "data").exists()


def test_explicit_and_legacy_external_settings(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    old = tmp_path / "legacy"
    monkeypatch.setattr(config, "_LEGACY_ZAPRET_ROOT", old)
    cfg.write_text('zapret_root = "legacy"\n', encoding="utf-8")
    original = cfg.read_bytes()
    assert Path(config.load_config(cfg).zapret_root) == tmp_path / "_runtime/engine"
    (old / "exe").mkdir(parents=True)
    (old / "exe/winws2.exe").write_bytes(b"test")
    assert Path(config.load_config(cfg).zapret_root) == old
    assert cfg.read_bytes() == original
    cfg.write_text('zapret_root = "custom"\n', encoding="utf-8")
    assert Path(config.load_config(cfg).zapret_root) == tmp_path / "custom"
    cfg.write_text(f'zapret_root = "{old.as_posix()}"\n', encoding="utf-8")
    assert Path(config.load_config(cfg).zapret_root) == old


def test_mirror_is_separate_and_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_PROJECT_ROOT", str(tmp_path))
    root = tmp_path / "_runtime/engine"
    for folder in ("exe", "bin", "lua", "windivert.filter"):
        path = root / folder / ("winws2.exe" if folder == "exe" else "test")
        path.parent.mkdir(parents=True)
        path.write_bytes(b"seed")
    active = layout.activate(zapret_root=app.load_config()["zapret_root"], data_root=tmp_path / "data")
    result = engine_workspace.ensure_mirror(active)
    assert len(result.copied) == 4 and not result.errors
    user = active.user_lua_dir / "my-settings.lua"
    user.write_bytes(b"private")
    assert engine_workspace.verify_mirror(active) == []
    assert engine_workspace.ensure_mirror(active).skipped == 4
    assert user.read_bytes() == b"private" and not (root / "user").exists()


def test_allowlist_is_closed_and_pinned(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import build_engine as builder

    manifest = json.loads((builder.PACKAGING / "engine-resources.json").read_bytes())
    for name in ("lua/circular-config.txt", "lua/combined-detector.lua", "lua/strategy-stats.lua",
                 "system/strategy_catalogs/winws2/tcp.txt"):
        assert name in manifest
    assert all(builder._ALLOWED.fullmatch(name) for name in manifest)
    for name in ("data/orch.sqlite", "user/lua/config.lua", "exe/WinDivert.dll", "lua/../x.lua",
                 "system/strategy_catalogs/winws2/other.txt", "lists/private.txt"):
        assert not builder._ALLOWED.fullmatch(name)
    monkeypatch.setattr(builder, "CACHE", tmp_path)
    (tmp_path / "zapret.tar.gz").write_bytes(b"tamper")
    with pytest.raises(ValueError, match="SHA-256"):
        builder.fetch("zapret.tar.gz")
    assert builder.verified(b"data", hashlib.sha256(b"data").hexdigest(), "test") == b"data"


def test_packaged_profiles_are_static_and_udp_pass_is_isolated(monkeypatch):
    from orch.core.runtime_config import build_orchestra_runtime_config

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import build_engine as builder

    manifest = json.loads((builder.PACKAGING / "engine-resources.json").read_bytes())
    raw = (builder.PACKAGING / "circular-config.txt").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == builder.PROFILE_SHA256
    source = raw.decode("utf-8")
    assert not re.search(r":strategy=\d+|@user/|[A-Za-z]:[\\/]", source)
    refs = set(re.findall(r"(?:bin|lua|windivert\.filter)/[A-Za-z0-9._-]+", source))
    assert refs - set(manifest) == {"lua/whitelist.txt"}

    runtime = build_orchestra_runtime_config(source)
    section = runtime.split(":key=unknown", 1)[1].split("\n--new", 1)[0]
    ids = []
    for row in section.splitlines():
        tags = re.findall(r":strategy=(\d+)", row)
        if tags:
            assert len(set(tags)) == 1
            ids.append(int(tags[0]))
    assert sorted(ids) == list(range(1, 98))
    assert re.findall(r"--lua-desync=(\w+):strategy=1\b", section) == ["pass"]
