"""Проверка релизов GitHub на подставных ответах, без сетевых запросов."""

from __future__ import annotations

import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient

from conftest import StubRunner
from orch.infra.config import load_config
from orch.service.api import create_app
from orch.service.commands import OrchestraService
from orch.service.events import EventBus
from orch.service.updates import UpdateChecker, build_version

REPO = "FuckingSherlock/ZapretAuto"
RELEASES_URL = f"https://github.com/{REPO}/releases"
ZIP = "ZapretAuto-win-x64.zip"
STATUS_FIELDS = {
    "state", "current_version", "latest_version", "release_url", "download_url", "checked_at", "message"
}


@pytest.fixture()
def make_checker(request):
    def make(fetch, *, repo=REPO, version="0.9.9", interval=86400):
        checker = UpdateChecker(repo, version, interval_seconds=interval, timeout=3, fetch_release=fetch)
        request.addfinalizer(checker.stop)
        return checker

    return make


@pytest.fixture()
def service(monkeypatch):
    svc = OrchestraService(event_bus=EventBus())
    monkeypatch.setattr(svc, "ensure_runner", lambda: StubRunner())
    monkeypatch.setattr(svc, "start", lambda: None)
    return svc


def _client(service, **kwargs):
    return TestClient(create_app(service, **kwargs), base_url="http://127.0.0.1")


def _release(tag="v0.10.0", **fields):
    return {"tag_name": tag, "draft": False, "prerelease": False, "assets": [], **fields}


def _wait_for_state(checker, expected):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        result = checker.status()
        if result["state"] == expected:
            return result
        if result["state"] not in {"idle", "checking"}:
            pytest.fail(f"Ожидался {expected}, получено {result}")
        time.sleep(0.01)
    pytest.fail(f"Не дождались состояния {expected}: {checker.status()}")


def test_automatic_start_checks_immediately_without_waiting_for_network(make_checker):
    started = threading.Event()
    respond = threading.Event()

    def fetch(repository, timeout):
        assert repository == REPO
        assert timeout == 3
        started.set()
        assert respond.wait(3)
        return _release()

    checker = make_checker(fetch)  # Повтор через сутки, первый запрос сразу.
    try:
        assert checker.status()["state"] == "idle"
        checker.start()
        assert started.wait(3)
        assert checker.status()["state"] == "checking"
    finally:
        respond.set()
    assert _wait_for_state(checker, "available")["checked_at"]


def test_repeats_at_interval_until_stop(make_checker):
    called_again = threading.Event()
    calls = []

    def fetch(_repo, _timeout):
        calls.append(time.monotonic())
        if len(calls) >= 2:
            called_again.set()
        return _release()

    interval = 0.1
    checker = make_checker(fetch, interval=interval)
    checker.start()
    assert called_again.wait(3)
    assert calls[1] - calls[0] >= interval * 0.8
    checker.stop()
    calls_after_stop = len(calls)
    time.sleep(interval * 2.5)
    assert len(calls) == calls_after_stop


def test_stop_does_not_wait_for_an_in_flight_request(make_checker):
    entered = threading.Event()
    respond = threading.Event()
    stopped = threading.Event()

    def fetch(_repo, _timeout):
        entered.set()
        assert respond.wait(4)
        return _release()

    checker = make_checker(fetch)

    def stop():
        checker.stop()
        stopped.set()

    stop_thread = threading.Thread(target=stop, daemon=True)
    checker.start()
    assert entered.wait(3)
    stop_thread.start()
    try:
        assert stopped.wait(2), "остановка ждёт зависший запрос"
    finally:
        respond.set()
        stop_thread.join(3)


def test_manual_api_checks_coalesce_while_fetch_is_in_flight(make_checker, service):
    entered = threading.Event()
    respond = threading.Event()
    calls = []

    def fetch(repo, timeout):
        calls.append((repo, timeout))
        entered.set()
        assert respond.wait(3)
        return _release()

    checker = make_checker(fetch)
    with _client(service, update_checker=checker) as client:
        url = "/api/app/update"
        assert client.get(url).json()["state"] == "idle"
        assert calls == []
        try:
            for _ in range(3):
                response = client.post(url + "/check")
                assert response.status_code == 200
                assert response.json()["state"] == "checking"
                assert entered.wait(3)
                assert client.get(url).json()["state"] == "checking"
        finally:
            respond.set()
        complete = _wait_for_state(checker, "available")
        assert client.get(url).json() == complete
        assert set(complete) == STATUS_FIELDS
        assert calls == [(REPO, 3)]


@pytest.mark.parametrize(
    ("version", "tag", "expected"),
    [
        ("0.9.9", "v0.10.0", "available"),
        ("0.10.0+build.8", "v0.10.0", "current"),
        ("1.0.0", "v0.150.999", "current"),
    ],
)
def test_versions_use_numeric_order_and_ignore_build_metadata(make_checker, version, tag, expected):
    checker = make_checker(lambda _repo, _timeout: _release(tag), version=version)
    checker.request_check()
    result = _wait_for_state(checker, expected)
    assert result["checked_at"]
    if expected == "available":
        assert result["latest_version"] == tag
        assert result["release_url"] == f"{RELEASES_URL}/tag/{tag}"
        assert result["download_url"] is None


def test_download_link_uses_validated_repo_and_tag_instead_of_release_metadata(make_checker):
    untrusted = "https://github.com.example.org/download"
    release = _release(
        html_url=untrusted,
        assets=[{"name": ZIP, "state": "uploaded", "browser_download_url": untrusted}],
    )
    checker = make_checker(lambda _repo, _timeout: release)
    checker.request_check()
    result = _wait_for_state(checker, "available")
    assert result["release_url"] == f"{RELEASES_URL}/tag/v0.10.0"
    assert result["download_url"] == f"{RELEASES_URL}/download/v0.10.0/{ZIP}"


@pytest.mark.parametrize("fields", [{"draft": True}, {"prerelease": True}])
def test_only_published_stable_releases_are_offered(make_checker, fields):
    checker = make_checker(lambda _repo, _timeout: _release(**fields))
    checker.request_check()
    result = _wait_for_state(checker, "unpublished")
    assert result["release_url"] is None
    assert result["download_url"] is None


def test_absent_release_is_distinct_from_network_error_and_next_check_can_recover(make_checker):
    def broken_fetch(_repo, _timeout):
        raise TimeoutError("synthetic timeout")

    fetches = iter([broken_fetch, lambda *_: None, lambda *_: _release()])
    checker = make_checker(lambda repo, timeout: next(fetches)(repo, timeout))
    for expected in ["error", "unpublished", "available"]:
        checker.request_check()
        result = _wait_for_state(checker, expected)
        assert result["checked_at"]


def test_configuration_default_and_opt_out(tmp_path):
    assert load_config(tmp_path / "absent.toml").update_repository == REPO
    config = tmp_path / "configured.toml"
    config.write_text('[updates]\nrepository = ""\n', encoding="utf-8")
    assert load_config(config).update_repository == ""


@pytest.mark.parametrize("repository", ["", "Octocat/Project/../Other"])
def test_missing_or_invalid_repository_does_not_fetch(make_checker, repository):
    calls = []

    def fetch(repo, _timeout):
        calls.append(repo)
        return _release()

    checker = make_checker(fetch, repo=repository)
    checker.start()
    result = checker.request_check()
    assert result["state"] in {"disabled", "error"}
    assert result["release_url"] is None
    assert calls == []


def test_api_instance_created_without_checker_stays_offline(service):
    with _client(service) as client:
        assert client.get("/api/app/update").json()["state"] == "disabled"
        assert client.post("/api/app/update/check").json()["state"] == "disabled"


def test_frozen_build_version_is_read_from_packaged_resource(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    (tmp_path / "version.txt").write_text("v12.34.56+build.7\n", encoding="utf-8")
    assert build_version() == "12.34.56"
