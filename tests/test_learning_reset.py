"""Reset through the actual API, isolated SQLite and synthetic runners only."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from conftest import StubRunner
from orch.core.learning_order import SECTION_ORDER, layout_for_runner
from orch.core.locked_strategies_manager import LockedStrategiesManager
from orch.infra import storage
from orch.service.api import create_app
from orch.service.commands import OrchestraService, ServiceError
from orch.service.events import EventBus

RESET = "/api/learned/reset"
STATS = storage.SECTION_LEARNING_STATS
SAVED_ORDER = {"version": 1, "orders": {"tls": [[2, "kept"]]}}
SOURCE = """--lua-desync=circular_quality:key=tls
--lua-desync=pass
--lua-desync=A
--lua-desync=B
--lua-desync=C
"""


@pytest.fixture()
def case(env, monkeypatch):
    manager = LockedStrategiesManager()
    manager.lock("example.org", 2, user_lock=True)
    manager.increment_history("example.org", 2, True)
    manager.flush_history()
    storage.set_json_section(SECTION_ORDER, SAVED_ORDER)
    runner = StubRunner(locked_manager=manager)
    runner.config_path = env.tmp / "config.txt"
    runner.config_path.write_text(SOURCE, encoding="utf-8")
    runner.user_lua_path = env.tmp
    runner._success_counts = {"example.org:2": 1}
    learned = env.tmp / "learned-strategies.lua"
    learned.write_text("stale", encoding="utf-8")
    svc = OrchestraService(event_bus=EventBus())
    monkeypatch.setattr(svc, "ensure_runner", lambda: runner)
    monkeypatch.setattr(svc, "_ensure_engines", lambda: svc._engines)
    client = TestClient(create_app(svc), base_url="http://127.0.0.1")
    return SimpleNamespace(
        runner=runner, manager=manager, svc=svc, client=client, learned=learned,
        ids=layout_for_runner(runner)["tls"],
    )


@pytest.mark.parametrize("body", [{"order": "reset"}, {"order": None}, {"order": True}, {"other": 1}, []])
def test_bad_request_does_not_stop_or_clear(case, body):
    case.runner.running = True
    assert case.client.post(RESET, json=body).status_code == 422
    assert case.runner.stop_calls == 0
    assert storage.get_orchestra_locked_map("tls") == {"example.org": 2}


def test_final_samples_are_ranked_before_clear_and_restart(case):
    assert SECTION_ORDER == storage.SECTION_LEARNING_ORDER
    r = case.runner
    r.running = True
    storage.set_orchestra_user_blocked("tls", {"other.org": [3]})
    storage.set_orchestra_whitelist_user_domains(["other.org"])
    storage.set_orchestra_lock_successes(8)
    storage.set_json_section(storage.SECTION_PRIORS, {"groups": {"some": {"tls": {"2": [100, 0]}}}})
    storage.set_json_section(storage.SECTION_DIRECT_OK, {"direct.org": {"askey": "tls"}})
    storage.upsert_process_observation("test.exe", 99)
    preserve = [storage.SECTION_PRIORS, storage.SECTION_DIRECT_OK]
    before = [storage.get_json_section(key) for key in preserve]
    observations = storage.get_process_observations()

    def flush():
        assert not r.is_running() and case.svc._op_lock.locked()
        assert storage.get_orchestra_history()
        return storage.set_json_section(STATS, {
            "version": 1, "counts": {case.ids[2]: [10, 90], case.ids[3]: [4, 1]},
        })

    r._learning_order_stats = SimpleNamespace(flush=flush)
    case.manager.save()  # A pending writer must not resurrect stale locks.
    response = case.client.post(RESET, json={"order": "recalculate"})
    assert response.json() == {"ok": True, "restarted": True, "order_recalculated": True}
    assert (r.stop_calls, r.start_calls, r.running) == (1, 1, True)
    case.manager.flush()
    assert [n for n, _ in storage.get_json_section(SECTION_ORDER)["orders"]["tls"]] == [3, 2, 4]
    assert not storage.get_json_section(STATS)
    assert not storage.get_orchestra_locked_map("tls") and not storage.get_orchestra_user_locked("tls")
    assert not storage.get_orchestra_history() and not case.manager.strategy_history
    assert not r._success_counts and not case.learned.exists()
    assert storage.get_orchestra_user_blocked("tls") == {"other.org": [3]}
    assert storage.get_orchestra_whitelist_user_domains() == ["other.org"]
    assert storage.get_orchestra_lock_successes() == 8
    assert [storage.get_json_section(key) for key in preserve] == before
    assert storage.get_process_observations() == observations


@pytest.mark.parametrize("counts", [{}, {"stale": [5, 0]}, {"bad": [-1, 0]}])
def test_no_matching_samples_preserve_previous_order(case, counts):
    storage.set_json_section(STATS, {"version": 1, "counts": counts})
    result = case.svc.learned_reset(order="recalculate")
    assert result == {"ok": True, "restarted": False, "order_recalculated": False}
    assert storage.get_json_section(SECTION_ORDER) == SAVED_ORDER
    assert not storage.get_json_section(STATS)
    assert not case.runner.start_calls


def test_keep_clears_cycle_only(case):
    storage.set_json_section(STATS, {"version": 1, "counts": {case.ids[3]: [1, 0]}})
    case.svc.learned_reset()
    assert storage.get_json_section(SECTION_ORDER) == SAVED_ORDER
    assert not storage.get_json_section(STATS)


def test_tx_failure_rolls_back_order_counters_and_locks(case, monkeypatch):
    case.runner.running = True
    stats = {"version": 1, "counts": {case.ids[3]: [1, 0]}}
    storage.set_json_section(STATS, stats)
    original = storage._write_orchestra_locked

    def fail(conn, doc):
        original(conn, doc)
        assert storage.get_json_section(SECTION_ORDER) != SAVED_ORDER
        raise RuntimeError("disk full")

    monkeypatch.setattr(storage, "_write_orchestra_locked", fail)
    with pytest.raises(ServiceError, match="не сброшено.*disk full"):
        case.svc.learned_reset(order="recalculate")
    storage.close_database()
    assert storage.get_orchestra_locked_map("tls") == {"example.org": 2}
    assert storage.get_json_section(STATS) == stats
    assert storage.get_json_section(SECTION_ORDER) == SAVED_ORDER
    assert case.manager.get_all() == {"example.org": 2} and case.learned.exists()
    assert case.runner.start_calls == 1 and case.runner.running


def test_stop_failure_does_not_clear(case):
    case.runner.running = True
    case.runner.stop = lambda: False
    with pytest.raises(ServiceError, match="не сброшено"):
        case.svc.learned_reset()
    assert storage.get_orchestra_history() and case.learned.exists()
    assert not case.runner.start_calls


def test_reader_still_alive_prevents_reset_and_second_process(case):
    case.runner.running = True
    case.runner.output_thread = SimpleNamespace(is_alive=lambda: True, join=lambda timeout: None)
    with pytest.raises(ServiceError, match="не сброшено"):
        case.svc.learned_reset()
    assert storage.get_orchestra_history() and case.learned.exists()
    assert not case.runner.start_calls


def test_stats_flush_failure_keeps_training(case):
    case.runner.running = True
    case.runner._learning_order_stats = SimpleNamespace(flush=lambda: False)
    with pytest.raises(ServiceError, match="не сброшено"):
        case.svc.learned_reset()
    assert storage.get_orchestra_history() and case.learned.exists()
    assert case.runner.running


def test_failed_restart_reports_commit(case):
    case.runner.running = True
    case.runner.start = lambda: False
    result = case.client.post(RESET)
    assert result.status_code == 500
    assert "Обучение сброшено, но" in result.json()["error"]["message"]
    assert not storage.get_orchestra_history() and not case.learned.exists()


def test_only_active_learning_instances_restart(case, monkeypatch):
    runners = {"general": case.runner, "other": StubRunner(LockedStrategiesManager()), "games": StubRunner()}
    case.runner.running = runners["games"].running = True
    runners["games"].learning_enabled = False
    case.svc._engines = SimpleNamespace(
        specs=[SimpleNamespace(name=name) for name in runners],
        get_runner=lambda name: runners[name],
        start_instance=lambda name: runners[name].start(),
        stop_instance=lambda name: runners[name].stop(),
    )
    monkeypatch.setattr(case.svc, "_publish_status", lambda force: None)
    assert case.svc.learned_reset() == {"ok": True, "restarted": True}
    assert (case.runner.stop_calls, case.runner.start_calls) == (1, 1)
    assert not runners["games"].stop_calls and not runners["games"].start_calls
    assert not runners["other"].stop_calls and not runners["other"].start_calls
