"""Pass First: ASGI requests, isolated config and inert runner(s) only."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from conftest import StubRunner
from orch.infra import config, config_toml_edit
from orch.service.api import create_app
from orch.service.commands import OrchestraService
from orch.service.events import EventBus


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_bytes(b"[dns]\nenabled = false\n[process_rules]\nenabled = false\n")
    monkeypatch.setattr(config, "config_path", lambda: cfg)
    monkeypatch.setattr(config, "_CACHED_CONFIG", None)
    service = OrchestraService(event_bus=EventBus())
    monkeypatch.setattr(service, "start", lambda: None)
    runner = StubRunner()
    runner.pass_first_enabled = False
    service._runner = runner
    client = TestClient(create_app(service), base_url="http://127.0.0.1")
    yield cfg, service, runner, client
    assert (runner.start_calls, runner.stop_calls, runner.restart_calls) == (0, 0, 0)
    client.close()


URL = "/api/pass-first"


def test_default_and_independent_save(env):
    cfg, svc, runner, client = env
    before = cfg.read_bytes() + b'[direct_first]\ngroups = ["game"]\n[probes]\nenabled = false\n'
    cfg.write_bytes(before)
    assert config.get_config().pass_first_enabled is False
    stopped = {
        "ok": True, "enabled": False, "restart_required": False,
        "runtime": "stopped", "active_instances": {},
        "unsupported_instances": [],
    }
    assert client.get(URL).json() == stopped
    assert cfg.read_bytes() == before
    reply = client.put(URL, json={"enabled": True})
    assert reply.json() == dict(stopped, enabled=True)
    assert svc.pass_first_status() == reply.json()
    assert cfg.read_bytes() == before + b"\n[pass_first]\nenabled = true\n"
    assert config.get_config().pass_first_enabled is True
    assert config.load_config(cfg).direct_first_groups == ("game",)
    assert config.get_config().probes_enabled is False


def test_running_and_reverting(env):
    _, svc, runner, client = env
    runner.running = True
    pending = {
        "ok": True, "enabled": True, "restart_required": True,
        "runtime": "off", "active_instances": {"single": False},
        "unsupported_instances": [],
    }
    assert client.put(URL, json={"enabled": True}).json() == pending
    assert client.get(URL).json() == pending
    assert runner.pass_first_enabled is False
    assert svc.pass_first_save({"enabled": False})["restart_required"] is False
    assert svc.pass_first_save({"enabled": True}) == pending
    runner.pass_first_enabled = True
    assert client.get(URL).json() == dict(
        pending, restart_required=False, runtime="on", active_instances={"single": True}
    )
    off_pending = client.put(URL, json={"enabled": False}).json()
    assert off_pending["runtime"] == "on"
    assert off_pending["enabled"] is False
    assert off_pending["restart_required"] is True
    runner.running = False
    assert client.get(URL).json() == dict(
        off_pending, restart_required=False, runtime="stopped", active_instances={}
    )


def test_all_active_instances_only(env):
    _, svc, primary, _ = env
    games = StubRunner()
    primary.running = games.running = True
    primary.pass_first_enabled = True
    games.pass_first_enabled = False
    runners = {"general": primary, "games": games}
    svc._engines = SimpleNamespace(
        specs=[SimpleNamespace(name=name) for name in runners],
        get_runner=runners.__getitem__,
    )
    mixed = svc.pass_first_save({"enabled": True})
    assert mixed == {
        "ok": True, "enabled": True, "restart_required": True, "runtime": "mixed",
        "active_instances": {"general": True, "games": False},
        "unsupported_instances": [],
    }
    games.pass_first_enabled = None
    assert svc.pass_first_status() == dict(
        mixed, runtime="unknown", active_instances={"general": True, "games": None}
    )
    games.running = False
    assert svc.pass_first_status() == dict(
        mixed, runtime="on", active_instances={"general": True}, restart_required=False
    )
    primary.running = False
    assert svc.pass_first_status() == dict(
        mixed, runtime="stopped", active_instances={}, restart_required=False
    )
    assert (games.start_calls, games.stop_calls, games.restart_calls) == (0, 0, 0)


@pytest.mark.parametrize("value", [None, 0, 1, "false", "true"])
def test_unknown_active_mode_is_not_off(env, value):
    _, _, runner, client = env
    runner.running = True
    runner.pass_first_enabled = value
    assert client.get(URL).json() == {
        "ok": True, "enabled": False, "restart_required": True,
        "runtime": "unknown", "active_instances": {"single": None},
        "unsupported_instances": [],
    }


def test_unsupported_active_instances_are_distinct_from_unknown(env):
    _, svc, primary, client = env
    games = StubRunner()
    primary.running = games.running = True
    primary.pass_first_supported = None
    primary.pass_first_enabled = True
    games.pass_first_supported = False
    games.pass_first_enabled = False
    runners = {"general": primary, "games": games}
    svc._engines = SimpleNamespace(
        specs=[SimpleNamespace(name=name) for name in runners],
        get_runner=runners.__getitem__,
    )
    expected = {
        "ok": True, "enabled": True, "restart_required": False, "runtime": "on",
        "active_instances": {"general": True, "games": None}, "unsupported_instances": ["games"],
    }
    assert client.put(URL, json={"enabled": True}).json() == expected
    assert client.get(URL).json() == expected
    primary.running = False
    assert client.get(URL).json() == dict(expected, runtime="unsupported", active_instances={"games": None})
    games.running = False
    assert client.get(URL).json() == dict(
        expected, runtime="stopped", active_instances={}, unsupported_instances=[]
    )
    assert (games.start_calls, games.stop_calls, games.restart_calls) == (0, 0, 0)


def test_unavailable_state_is_not_invented(env, monkeypatch):
    _, svc, runner, client = env

    def unavailable():
        raise OSError("no status")

    monkeypatch.setattr(runner, "is_running", unavailable)
    state = client.get(URL).json()
    assert state["runtime"] == "unknown"
    assert state["active_instances"] == {}
    svc._runner = None
    monkeypatch.setattr(svc, "ensure_runner", lambda: pytest.fail("created a runner"))
    assert client.get(URL).json() == dict(state, runtime="stopped")


@pytest.mark.parametrize("value", [None, 0, 1, [], {}, "true", "false", "0"])
def test_strict_boolean(env, value):
    cfg, svc, _, client = env
    before = cfg.read_bytes()
    response = client.put(URL, json={"enabled": value})
    assert response.status_code == 400
    assert response.json()["error"]["message"]
    with pytest.raises(ValueError):
        svc.pass_first_save({"enabled": value})
    assert cfg.read_bytes() == before


@pytest.mark.parametrize("payload", [{}, True, [], {"extra": True, "enabled": True}])
def test_bad_structure(env, payload):
    cfg, _, _, client = env
    before = cfg.read_bytes()
    assert client.put(URL, json=payload).status_code == 400
    assert cfg.read_bytes() == before


def test_bom_comments_no_final_newline_and_cache(env):
    cfg, svc, _, client = env
    before = (
        b"\xef\xbb\xbf[engines]\r\nenabled = false\r\n"
        b"[pass_first] # comment\r\n\t enabled  = false  # flag\r\nother = 3"
    )
    cfg.write_bytes(before)
    assert svc.pass_first_save({"enabled": True})["enabled"] is True
    assert cfg.read_bytes() == before.replace(b"false  # flag", b"true  # flag")
    assert config.load_config().pass_first_enabled is True
    assert client.put(URL, json={"enabled": False}).status_code == 200
    assert cfg.read_bytes() == before


@pytest.mark.parametrize("content", [
    b"broken = [", b"\xff", b"pass_first = 3", b'[pass_first]\nenabled = "yes"',
    b"[pass_first]\nenabled = 1", b"[[pass_first]]\nenabled = true",
])
def test_malformed_config_refuses_to_write(env, content):
    cfg, _, _, client = env
    cfg.write_bytes(content)
    assert config.load_config().pass_first_enabled is False
    assert client.get(URL).status_code == 500
    assert client.put(URL, json={"enabled": True}).status_code == 500
    assert cfg.read_bytes() == content


def test_synthetic_header_in_multiline_string_cannot_edit_other_fields(env):
    cfg, _, _, client = env
    before = b'notes = """\n[pass_first]\nenabled = false\n"""\n[pass_first]\nenabled = false\n'
    cfg.write_bytes(before)
    assert client.put(URL, json={"enabled": True}).status_code == 500
    assert cfg.read_bytes() == before


def test_write_and_read_failure(env, monkeypatch):
    cfg, _, _, client = env
    before = cfg.read_bytes()

    def deny(*args):
        raise PermissionError("test")

    monkeypatch.setattr(config_toml_edit.os, "replace", deny)
    assert client.put(URL, json={"enabled": True}).status_code == 500
    assert cfg.read_bytes() == before
    assert not cfg.with_suffix(".toml.tmp").exists()
    assert config.get_config().pass_first_enabled is False
    cfg.rename(cfg.with_name("hidden"))
    assert client.get(URL).status_code == 500
    assert client.put(URL, json={"enabled": True}).status_code == 500
    assert not cfg.exists()
