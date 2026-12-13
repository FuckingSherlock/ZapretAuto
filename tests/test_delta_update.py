"""Проверка загрузки обновлений без сети и работающего приложения."""
from __future__ import annotations

import hashlib
import io
import json
import threading
import time
import os
import subprocess
from pathlib import Path
from urllib.error import HTTPError
import zipfile

import pytest
from fastapi.testclient import TestClient

from orch.service.delta_update import DeltaUpdater
from orch.service.update_pack import INDEX_NAME, INDEX_PATH, PACK_NAME, parse_index
from orch.service.api import create_app
from orch.service.commands import OrchestraService
from orch.service.events import EventBus

REPO = "FuckingSherlock/ZapretAuto"


class Checker:
    def status(self):
        return {"state": "available", "latest_version": "v1.2.3"}


def legacy(download):
    def fetch(url, limit):
        if url.endswith("/" + INDEX_NAME):
            raise HTTPError(url, 404, "missing v2 index", {}, None)
        return download(url, limit)
    return fetch


def entry(path, content):
    digest = hashlib.sha256(content).hexdigest()
    return {"path": path, "sha256": digest, "size": len(content), "asset": f"file-{digest}.zip"}


def zip_content(content):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("content", content)
    return out.getvalue()


def wait(updater):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        result = updater.status()
        if result["state"] in {"ready", "error", "idle"}:
            return result
        time.sleep(0.01)
    pytest.fail(f"Нет результата: {updater.status()}")


def test_builder_manifest(tmp_path):
    from scripts.build_exe import _write_release_zip, _write_update_assets

    (tmp_path / "ZapretAuto.exe").write_bytes(b"launcher")
    (tmp_path / "ZapretAuto.Backend.exe").write_bytes(b"backend")
    (tmp_path / "_runtime").mkdir()
    (tmp_path / "_runtime/version.txt").write_bytes(b"1.2.3")
    assets = tmp_path / "assets"
    _write_update_assets(assets, tmp_path, "1.2.3")
    raw = (assets / INDEX_NAME).read_bytes()
    index = parse_index(raw, "1.2.3")
    assert {p.name for p in assets.iterdir()} == {INDEX_NAME, PACK_NAME}
    assert [i["path"] for i in index["files"]] == ["ZapretAuto.Backend.exe", "_runtime/version.txt"]
    assert (assets / PACK_NAME).stat().st_size == index["pack_size"]
    archive = tmp_path / "ZapretAuto-win-x64.zip"
    _write_release_zip(archive, tmp_path)
    with zipfile.ZipFile(archive) as release:
        assert release.read(INDEX_PATH) == raw
        assert {"config.toml", "ZapretAuto.exe"} <= set(release.namelist())


def test_only_changed_content_downloaded_once_and_user_files_untouched(tmp_path, tmp_path_factory):
    (tmp_path / "_runtime").mkdir()
    (tmp_path / "_runtime" / "same").write_bytes(b"same")
    (tmp_path / "ZapretAuto.Backend.exe").write_bytes(b"exe")
    (tmp_path / "config.toml").write_bytes(b"config")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "orch.sqlite").write_bytes(b"learned")
    files = [entry("ZapretAuto.Backend.exe", b"exe"), entry("_runtime/same", b"same"), entry("_runtime/a", b"new"), entry("_runtime/b", b"new")]
    calls = []

    def download(url, limit):
        calls.append(url)
        if url.endswith("ZapretAuto-manifest.json"):
            return json.dumps({"version": "1.2.3", "files": files}).encode()
        return zip_content(b"new")

    updater = DeltaUpdater(REPO, tmp_path, Checker(), download=legacy(download),
                           stage_factory=lambda: tmp_path_factory.mktemp("update-stage"))
    updater.start()
    result = wait(updater)
    assert result["state"] == "ready", result
    assert len(calls) == 2
    assert (tmp_path / "config.toml").read_bytes() == b"config"
    assert (tmp_path / "data" / "orch.sqlite").read_bytes() == b"learned"
    assert not (tmp_path / "_runtime" / "a").exists()


@pytest.mark.parametrize("paths", [
    ["ZapretAuto.exe"],
    ["../config.toml"], ["data/orch.sqlite"], ["_runtime/../../config.toml"],
    ["_runtime/A", "_runtime/a"], ["C:/Windows/x"],
])
def test_rejects_unsafe_or_duplicate_paths_before_downloading_assets(tmp_path, paths):
    calls = []
    def download(url, limit):
        calls.append(url)
        files = [entry("ZapretAuto.Backend.exe", b"exe")] + [entry(p, b"x") for p in paths]
        return json.dumps({"version": "1.2.3", "files": files}).encode()
    updater = DeltaUpdater(REPO, tmp_path, Checker(), download=legacy(download))
    updater.start()
    assert wait(updater)["state"] == "error"
    assert len(calls) == 1


def test_wrong_hash_does_not_prepare_update(tmp_path):
    (tmp_path / "ZapretAuto.Backend.exe").write_bytes(b"exe")
    manifest = {"version": "1.2.3", "files": [entry("ZapretAuto.Backend.exe", b"exe"), entry("_runtime/a", b"expected")]}
    def download(url, limit):
        return json.dumps(manifest).encode() if url.endswith(".json") else zip_content(b"bad")
    updater = DeltaUpdater(REPO, tmp_path, Checker(), download=legacy(download),
                           stage_factory=lambda: tmp_path)
    updater.start()
    assert wait(updater)["state"] == "error"
    assert not (tmp_path / "_runtime" / "a").exists()


def test_repeated_start_coalesces_inflight_download(tmp_path):
    (tmp_path / "ZapretAuto.Backend.exe").write_bytes(b"exe")
    started, release = threading.Event(), threading.Event()
    calls = []
    def download(url, limit):
        calls.append(url)
        started.set()
        assert release.wait(5)
        return json.dumps({"version": "1.2.3", "files": [entry("ZapretAuto.Backend.exe", b"exe")]}).encode()
    updater = DeltaUpdater(REPO, tmp_path, Checker(), download=legacy(download))
    try:
        updater.start()
        assert started.wait(3)
        updater.start()
        assert len(calls) == 1
    finally:
        release.set()
    wait(updater)


@pytest.mark.parametrize("apply_state,should_exit", [("applying", True), ("error", False)])
def test_api_shutdown_only_after_helper_started(monkeypatch, apply_state, should_exit):
    class FakeUpdater:
        def status(self):
            return {"state": "ready"}

        def start(self):
            return {"state": "downloading"}

        def apply(self):
            return {"state": apply_state}

    scheduled = []
    class FakeTimer:
        def __init__(self, _delay, fn, args):
            self.fn, self.args = fn, args

        def start(self):
            scheduled.append((self.fn, self.args))

    monkeypatch.setattr("orch.service.api.threading.Timer", FakeTimer)
    service = OrchestraService(event_bus=EventBus())
    exit_reasons = []
    app = create_app(service, delta_updater=FakeUpdater(), on_exit=exit_reasons.append)
    client = TestClient(app, base_url="http://127.0.0.1")
    assert client.get("/api/app/update/delta").json()["state"] == "ready"
    assert client.post("/api/app/update/delta/start").json()["state"] == "downloading"
    assert client.post("/api/app/update/delta/apply").json()["state"] == apply_state
    assert bool(scheduled) is should_exit
    if should_exit:
        callback, args = scheduled[0]
        callback(*args)
        assert exit_reasons == ["update"]


def test_helper_rejects_untrusted_stage_without_touching_user_data(tmp_path):
    root = tmp_path / "install"
    root.mkdir(exist_ok=True)
    (root / "config.toml").write_bytes(b"config")
    (root / "data").mkdir()
    (root / "data" / "orch.sqlite").write_bytes(b"learned")
    stage = tmp_path / "not-a-valid-stage"
    stage.mkdir()
    helper = Path(__file__).resolve().parents[1] / "packaging" / "update_helper.ps1"
    env = dict(os.environ, ProgramData=str(tmp_path))
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(helper), "-Stage", str(stage), "-ParentPid", "0"],
        env=env, capture_output=True, timeout=15,
    )
    assert result.returncode != 0
    assert (root / "config.toml").read_bytes() == b"config"
    assert (root / "data" / "orch.sqlite").read_bytes() == b"learned"
