"""Synthetic RTT evidence and isolated SQLite only. No live engine or network."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from conftest import StubRunner
from orch.core.learning_order import layouts, rank_order
from orch.core.locked_strategies_manager import LockedStrategiesManager
from orch.infra import storage
from orch.service.api import create_app
from orch.service.commands import OrchestraService, ServiceError
from orch.service.events import EventBus

SOURCE = """--lua-desync=circular_quality:key=tls
--lua-desync=pass
--lua-desync=A
--lua-desync=B
--lua-desync=C
--lua-desync=D
--lua-desync=E
--lua-desync=F
"""
LAYOUT = layouts(SOURCE)
IDS = LAYOUT["tls"]
X, Y, Z = "a" * 64, "b" * 64, "c" * 64
RTT = storage.SECTION_LEARNING_RTT
STATS = storage.SECTION_LEARNING_STATS
ORDER = storage.SECTION_LEARNING_ORDER


def _doc(by_id):
    return {"version": 1, "buckets": {"tls": {IDS[n]: targets for n, targets in by_id.items()}}}


def _order(counts, rtt, previous=None):
    result = rank_order(LAYOUT, {"tls": counts}, previous, rtt=rtt)
    return [n for n, _ in result["orders"]["tls"]]


def test_leader_bounded_cohorts_and_untested_slots():
    counts = {2: [100, 0], 3: [99, 1], 4: [95, 5], 5: [94, 6], 6: [0, 4]}
    evidence = _doc({
        2: {X: [50, 50, 50]}, 3: {Y: [1, 1, 1]}, 4: {X: [10, 11, 5000]},
        5: {X: [3] * 3}, 6: {X: [2] * 3}, 7: {X: [1] * 3},
    })
    # 3 has no match. 5 is only 1pp behind 4, but 6pp behind leader 2.
    assert _order(counts, evidence) == [4, 3, 2, 5, 6, 7]
    assert _order(counts, None) == [2, 3, 4, 5, 6, 7]


def test_matched_buckets_are_normalized_and_not_weighted_by_traffic():
    counts = {2: [4, 0], 3: [4, 0]}
    # 3 halves X and is 10% slower on Y. A raw average or sample weighting
    # would let the distant or busier server dominate. Z isn't shared.
    data = {2: {X: [10] * 3, Y: [1000] * 31, Z: [1] * 31},
            3: {X: [5] * 3, Y: [1100] * 31}}
    for rows in (data, {n: dict(reversed(d.items())) for n, d in reversed(data.items())}):
        assert _order(counts, _doc(rows))[:2] == [3, 2]


@pytest.mark.parametrize("targets", [
    {X: [1, 1]}, {Y: [1] * 3}, {X: [1, 1, True, 0, float("nan"), -2, "1"]},
    {X: [50] * 3}, {"192.0.2.1": [1] * 3},
])
def test_insufficient_or_incomparable_evidence_preserves_previous_tie_order(targets):
    previous = rank_order(LAYOUT, {"tls": {3: [1, 0]}})
    evidence = _doc({2: targets, 3: {X: [50] * 3}})
    assert _order({2: [9, 0], 3: [7, 0]}, evidence, previous)[:2] == [3, 2]


def test_hash_only_bounded_windows_and_capacity(env, monkeypatch):
    monkeypatch.setattr(storage, "_RTT_BUCKETS", 2)
    for value in (0, -1, float("inf"), float("nan"), True, "1", 60_001):
        assert not storage.record_learning_rtt("tls", IDS[2], X, value)
    assert not storage.record_learning_rtt("tls", IDS[2], "192.0.2.1", 5)
    assert not storage.record_learning_rtt("tls", "target.test", X, 5)
    assert not storage.record_learning_rtt("other", IDS[2], X, 5)
    assert storage.get_json_section(RTT) is None
    for ms in range(1, 36):
        assert storage.record_learning_rtt("tls", IDS[2], X, ms)
    assert storage.record_learning_rtt("tls", IDS[3], X, 41.5)
    assert not storage.record_learning_rtt("tls", IDS[4], Y, 42)
    assert storage.record_learning_rtt("tls", IDS[3], X, 42)
    assert storage.get_json_section(RTT) == _doc({2: {X: list(range(5, 36))}, 3: {X: [41.5, 42]}})


def test_concurrent_writes_and_wrong_version(env):
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(lambda ms: storage.record_learning_rtt("tls", IDS[2], X, ms), range(1, 21)))
    assert sorted(storage.get_learning_rtt()["buckets"]["tls"][IDS[2]][X]) == list(range(1, 21))
    unsupported = {"version": 2, "buckets": {}}
    storage.set_json_section(RTT, unsupported)
    assert not storage.record_learning_rtt("tls", IDS[2], X, 123)
    assert storage.get_json_section(RTT) == unsupported


@pytest.fixture
def service(env, monkeypatch):
    runner = StubRunner(locked_manager=LockedStrategiesManager())
    runner.config_path = env.tmp / "config.txt"
    runner.config_path.write_text(SOURCE, encoding="utf-8")
    svc = OrchestraService(event_bus=EventBus())
    monkeypatch.setattr(svc, "ensure_runner", lambda: runner)
    monkeypatch.setattr(svc, "_ensure_engines", lambda: svc._engines)
    storage.set_json_section(STATS, {"version": 1, "counts": {IDS[2]: [9, 0], IDS[3]: [19, 1]}})
    storage.set_json_section(RTT, _doc({2: {X: [50] * 3}, 3: {X: [5] * 2}}))
    storage.set_json_section(ORDER, rank_order(LAYOUT, {"tls": {2: [1, 0]}}))
    return svc, runner


@pytest.mark.parametrize("mode,first", [("keep", 2), ("recalculate", 3)])
def test_api_consumes_final_sample_and_clears_cycle(service, mode, first):
    svc, runner = service
    runner._live_rtt = SimpleNamespace(close=lambda: storage.record_learning_rtt("tls", IDS[3], X, 5))
    client = TestClient(create_app(svc), base_url="http://127.0.0.1")
    result = client.post("/api/learned/reset", json={"order": mode})
    assert result.status_code == 200
    assert storage.get_json_section(ORDER)["orders"]["tls"][0][0] == first
    assert storage.get_json_section(STATS) is None and storage.get_json_section(RTT) is None


def test_failed_flush_or_reset_preserves_rtt_and_counts(service, monkeypatch):
    svc, runner = service
    runner._live_rtt = SimpleNamespace(close=lambda: False)
    assert storage.record_learning_rtt("tls", IDS[3], X, 5)
    saved = [storage.get_json_section(key) for key in (ORDER, STATS, RTT)]
    with pytest.raises(ServiceError, match="RTT"):
        svc.learned_reset("recalculate")
    assert [storage.get_json_section(key) for key in (ORDER, STATS, RTT)] == saved

    def fail(conn, doc):
        assert storage.get_json_section(ORDER)["orders"]["tls"][0][0] == 3
        raise RuntimeError("disk full")

    runner._live_rtt = None
    monkeypatch.setattr(storage, "_write_orchestra_locked", fail)
    with pytest.raises(ServiceError, match="disk full"):
        svc.learned_reset("recalculate")
    storage.close_database()
    assert [storage.get_json_section(key) for key in (ORDER, STATS, RTT)] == saved
