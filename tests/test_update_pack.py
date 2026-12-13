"""Интеграция сборщика, HTTP Range и API подготовки. Без внешней сети."""

from __future__ import annotations

import hashlib
import json
import time
from urllib.error import HTTPError

import pytest
from fastapi.testclient import TestClient

from orch.service import delta_update as delta
from orch.service.api import create_app
from orch.service.commands import OrchestraService
from orch.service.events import EventBus
from orch.service.update_pack import (
    BACKEND, BLOCK_SIZE, INDEX_NAME, INDEX_PATH, PACK_NAME, VERSION_PATH, parse_index, write_pack,
)
from orch.service.updates import UpdateChecker

REPO = "FuckingSherlock/ZapretAuto"
BASE = f"https://github.com/{REPO}/releases/download/v1.2.3/"


class Checker:
    def status(self):
        return {"state": "available", "latest_version": "v1.2.3"}


def install(root, extra=None, backend=b"backend", version="1.2.3"):
    (root / "_runtime").mkdir(parents=True)
    (root / BACKEND).write_bytes(backend)
    (root / VERSION_PATH).write_text(version, encoding="utf-8")
    (root / "config.toml").write_bytes(b"private")
    for path, data in (extra or {}).items():
        (root / "_runtime" / path).write_bytes(data)
    return root


def assets(tmp_path, extra=None, backend=b"backend"):
    staged = install(tmp_path / "build", extra, backend)
    destination = tmp_path / "assets"
    write_pack(destination, staged, "1.2.3")
    return (destination / INDEX_NAME).read_bytes(), (destination / PACK_NAME).read_bytes()


def updater_for(root, raw, pack, stage, calls):
    def download(url, limit):
        calls.append(url)
        assert url == BASE + INDEX_NAME and len(raw) <= limit
        return raw

    def ranged(url, start, length, total):
        calls.append((url, start, length))
        assert url == BASE + PACK_NAME and total == len(pack)
        return pack[start:start + length]

    def make_stage():
        stage.mkdir()
        return stage

    return delta.DeltaUpdater(REPO, root, Checker(), download=download, download_range=ranged,
                              stage_factory=make_stage)


def test_api_stages_only_missing_blocks_across_files(tmp_path):
    a, b, c = (bytes([i]) * BLOCK_SIZE for i in range(3))
    root = install(tmp_path / "install", backend=a + b + a)
    raw, pack = assets(tmp_path, {"copy": c, "moved": b, "empty": b""}, backend=a + c + a)
    index = parse_index(raw)
    block = index["blocks"][index["files"][0]["blocks"][1]]
    calls = []
    stage = tmp_path / "stage"
    updater = updater_for(root, raw, pack, stage, calls)
    service = OrchestraService(event_bus=EventBus())
    app = create_app(service, delta_updater=updater)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        route = "/api/app/update/delta"
        assert client.post(route + "/start").json()["state"] == "downloading"
        deadline = time.monotonic() + 5
        while (result := client.get(route).json())["state"] == "downloading":
            assert time.monotonic() < deadline
            time.sleep(0.01)
    assert result["state"] == "ready", result
    assert (result["changed"], result["bytes"]) == (4, block["length"])
    assert calls == [BASE + INDEX_NAME, (BASE + PACK_NAME, block["offset"], block["length"])]
    for data in [a + c + a, c, b, b"", raw]:
        assert (stage / "files" / hashlib.sha256(data).hexdigest()).read_bytes() == data
    assert (root / BACKEND).read_bytes() == a + b + a
    assert (root / "config.toml").read_bytes() == b"private"


def test_identical_install_needs_no_ranges_or_stage(tmp_path):
    root = install(tmp_path / "installed")
    raw, pack = assets(tmp_path)
    stage, calls = tmp_path / "stage", []
    updater = updater_for(root, raw, pack, stage, calls)
    updater._prepare()
    assert updater.status()["state"] == "idle"
    assert updater.status()["bytes"] == 0
    assert calls == [BASE + INDEX_NAME]
    assert not stage.exists()


def test_only_unchanged_owned_obsolete_files_are_scheduled_for_removal(tmp_path):
    root = install(tmp_path / "installed", {"old": b"x", "modified": b"y"})
    write_pack(tmp_path / "old-assets", root, "1.2.3")
    (root / "_runtime/modified").write_bytes(b"user")
    (root / "_runtime/private").write_bytes(b"user")
    raw, pack = assets(tmp_path)
    stage, calls = tmp_path / "stage", []
    updater = updater_for(root, raw, pack, stage, calls)
    updater._prepare()
    assert updater.status()["state"] == "ready"
    assert updater.status()["changed"] == 1
    assert calls == [BASE + INDEX_NAME]
    plan = json.loads((stage / "plan.json").read_text())
    assert [i["path"] for i in plan["files"] if i.get("delete")] == ["_runtime/old"]
    assert (root / "_runtime/old").is_file()
    assert (root / "_runtime/private").read_bytes() == b"user"


def test_range_grouping_never_includes_current_blocks_or_oversized_requests(monkeypatch):
    monkeypatch.setattr(delta, "_MAX_RANGE", 15)
    blocks = [{"length": 7}] * 8
    assert list(delta._ranges({0, 1, 2, 4, 5, 7}, blocks)) == [
        ([0, 1], 14), ([2], 7), ([4, 5], 14), ([7], 7),
    ]


@pytest.mark.parametrize("status,content_range,length,encoding,data,reads,success", [
    (206, "bytes 5-7/20", "3", "identity", b"abc", 1, True),
    (200, None, "20", "identity", b"not read", 0, False),
    (206, "bytes 4-6/20", "3", "identity", b"abc", 0, False),
    (206, "bytes 5-7/21", "3", "identity", b"abc", 0, False),
    (206, "bytes 5-7/20", "4", "identity", b"abc", 0, False),
    (206, "bytes 5-7/20", "3", "gzip", b"abc", 0, False),
    (206, "bytes 5-7/20", "3", "identity", b"ab", 1, False),
    (206, "bytes 5-7/20", "3", "identity", b"abcd", 1, False),
])
def test_range_http_contract(monkeypatch, status, content_range, length, encoding, data, reads, success):
    class Response:
        def __init__(self):
            self.status = status
            self.headers = {"Content-Range": content_range, "Content-Length": length, "Content-Encoding": encoding}
            self.reads = 0

        def open(self, request, timeout):
            assert request.headers["Range"] == "bytes=5-7"
            assert request.headers["Accept-encoding"] == "identity"
            return self

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self, limit):
            self.reads += 1
            assert limit == 4
            return data

    response = Response()
    monkeypatch.setattr(delta, "build_opener", lambda *_: response)
    if success:
        assert delta._download_range(BASE + PACK_NAME, 5, 3, 20) == b"abc"
    else:
        with pytest.raises(ValueError):
            delta._download_range(BASE + PACK_NAME, 5, 3, 20)
    assert response.reads == reads


@pytest.mark.parametrize("mutate", [
    lambda i: i.update(format=1),
    lambda i: i.update(pack="../malicious.pack"),
    lambda i: i.update(pack_size=i["pack_size"] + 1),
    lambda i: i["blocks"][0].update(offset=-1),
    lambda i: i["blocks"][1].update(offset=0),
    lambda i: i["blocks"][0].update(length=True),
    lambda i: i["blocks"][0].update(size=BLOCK_SIZE + 1),
    lambda i: i["files"][0].update(blocks=[-1]),
    lambda i: i["files"][0].update(blocks=[True]),
    lambda i: i["files"][0].update(path="_runtime/../config.toml"),
    lambda i: i["files"][0].update(path=INDEX_PATH),
    lambda i: i["files"][0].update(sha256=i["files"][1]["sha256"]),
    lambda i: i["files"].append(dict(i["files"][-1], path=VERSION_PATH + "/child")),
    lambda i: i["files"].append(dict(i["files"][-1], path=VERSION_PATH.upper().replace("_RUNTIME", "_runtime"))),
])
def test_bad_index_fails_before_network_or_staging(tmp_path, mutate):
    raw, pack = assets(tmp_path)
    index = json.loads(raw)
    mutate(index)
    calls, stage = [], tmp_path / "stage"
    updater = updater_for(tmp_path, json.dumps(index).encode(), pack, stage, calls)
    updater._prepare()
    assert updater.status()["state"] == "error"
    assert calls == [BASE + INDEX_NAME]
    assert not stage.exists()


@pytest.mark.parametrize("damage", ["compressed", "content", "whole", "trailing"])
def test_verify_compressed_block_unpacked_block_and_complete_file(tmp_path, damage):
    root = install(tmp_path / "installed", backend=b"old")
    raw, pack = assets(tmp_path)
    index = json.loads(raw)
    if damage == "compressed":
        pack = bytes([pack[0] ^ 1]) + pack[1:]
    elif damage == "content":
        index["blocks"][0]["sha256"] = "0" * 64
    elif damage == "whole":
        index["files"][0]["sha256"] = "0" * 64
    else:
        block = index["blocks"][0]
        end = block["length"]
        pack = pack[:end] + b"!" + pack[end:]
        block["length"] += 1
        block["compressed_sha256"] = hashlib.sha256(pack[:end + 1]).hexdigest()
        index["blocks"][1]["offset"] += 1
        index["pack_size"] += 1
    calls, stage = [], tmp_path / "stage"
    updater = updater_for(root, json.dumps(index).encode(), pack, stage, calls)
    updater._prepare()
    assert updater.status()["state"] == "error"
    assert "ZIP" in updater.status()["message"]
    assert len(calls) == 2 and not (stage / "plan.json").exists()
    assert (root / BACKEND).read_bytes() == b"old"
    with pytest.raises(RuntimeError):
        updater.apply()


def test_no_legacy_downgrade_on_transient_error(tmp_path):
    calls = []

    def fail(url, limit):
        calls.append(url)
        raise HTTPError(url, 503, "unavailable", {}, None)

    updater = delta.DeltaUpdater(REPO, tmp_path, Checker(), download=fail)
    updater._prepare()
    assert updater.status()["state"] == "error"
    assert calls == [BASE + INDEX_NAME]


def test_zip_remains_discoverable_for_the_first_manual_upgrade():
    release = {
        "tag_name": "v1.2.3",
        "assets": [{"name": name} for name in ("ZapretAuto-win-x64.zip", INDEX_NAME, PACK_NAME)],
    }
    checker = UpdateChecker(REPO, "0.1.0", fetch_release=lambda *_: release)
    assert checker._check()["download_url"] == BASE + "ZapretAuto-win-x64.zip"
