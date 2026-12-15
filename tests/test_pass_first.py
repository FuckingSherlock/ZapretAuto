"""Pass First: offline profile generation + the actual Lua gate, no driver/network."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import re
import shlex
from types import SimpleNamespace

import pytest

from orch.infra import config as _config
from orch.core import pass_first as pf
from orch.core.learning_order import layouts
from orch.core.orchestra_runner import OrchestraRunner
from orch.core.runtime_config import build_orchestra_runtime_config
from orch.infra.config import DEFAULT_ENGINE_INSTANCES

# Use only the bundled, reproducible release fixture. Never inspect a user's data/.
DONOR = Path(__file__).resolve().parents[1] / "dist/ZapretAuto/_runtime/engine/lua/circular-config.txt"


def set_app_config(monkeypatch, **overrides):
    cfg = _config.AppConfig(**overrides)
    monkeypatch.setattr(_config, "_CACHED_CONFIG", cfg)
    return cfg



SOURCE = """--lua-init=@lua/zapret-lib.lua
--wf-tcp-in=443
--wf-tcp-out=443
--filter-tcp=443
--in-range=-d100
--out-range=-d10
--lua-desync=circular_quality:key=tls
--lua-desync=pass
--lua-desync=sentinel --lua-desync=sentinel2
--new
--filter-udp=1-65535
--in-range=-d50
--out-range=-d50
--lua-desync=circular_quality:key=unknown
--payload=all
--lua-desync=pass
--new
--filter-tcp=8443
"""


def _guarded_profiles(text):
    baseline = build_orchestra_runtime_config(text)
    guarded = pf.guard_runtime(baseline)
    before = re.split(r"(?m)^--new.*$", baseline)
    after = re.split(r"(?m)^--new.*$", guarded)
    assert len(before) == len(after)
    for old, new in zip(before, after):
        if "--lua-desync=" not in old or "--filter-udp=" in old:
            assert new == old
            continue
        # Model the C parser's per-profile mutable input, output and payload
        # filters. Prove gate precedence AND unchanged subsequent commands.
        def commands(body):
            scope = {"--in-range": "x", "--out-range": "a", "--payload": "all"}
            for line in body.splitlines():
                if not line.startswith(("--in-range=", "--out-range=", "--payload=", "--lua-desync=")):
                    continue
                for word in shlex.split(line):
                    key, _, arg = word.partition("=")
                    if key in scope:
                        scope[key] = arg
                    elif key == "--lua-desync":
                        yield word, tuple(scope.values())
        original = list(commands(old))
        gate, *rest = commands(new)
        assert gate[0] == pf.GATE
        assert rest == original
        assert new.count(pf.GATE) == 1
        assert gate[1] == ("a", "a", "all")
    return guarded


def test_generated_profiles_and_unchanged_filters():
    assert _guarded_profiles(SOURCE).count(pf.GATE) == 1
    _guarded_profiles("--filter-udp=443\n--payload=foo\n--lua-desync=sample\n")
    _guarded_profiles("--filter-udp=443\n--lua-desync=sample\n--in-range=a\n--lua-desync=next\n")
    _guarded_profiles("--wf-tcp-out=443\n--wf-tcp-in=443\n--filter-tcp=443\n"
                      "--payload=foo\n--out-range=x\n--lua-desync=sample\n")


def test_real_donor_udp_including_discord_unchanged():
    if not DONOR.is_file():
        pytest.skip("Build the release bundle to exercise its optional stock profile")
    source = DONOR.read_text("utf-8-sig")
    guarded = _guarded_profiles(source)
    assert guarded.count(pf.GATE) == 3
    discord = next(block for block in guarded.split("--new") if "--filter-l7=discord" in block)
    assert pf.GATE not in discord
    assert "--lua-desync=circular_quality:key=discord" in discord


@pytest.mark.parametrize("capture", [
    "", "--wf-tcp-out=443\n", "--wf-tcp-in=443\n", "--wf-tcp-out=80\n--wf-tcp-in=443\n",
    "--wf-tcp-out=443\n--wf-tcp-in=443,~80\n", "--wf-tcp-out=443\n--wf-tcp-in=0\n",
    "--wf-tcp-out=443\n--wf-tcp-in=443\n--wf-tcp-in=443\n",
    "--wf-tcp-out=443\n--wf-tcp-in=443\n--filter-udp=443\n",
])
def test_ambiguous_mixed_or_one_sided_capture_does_not_cancel_stock(capture):
    source = capture + "--filter-tcp=443\n--lua-desync=sample\n"
    assert pf.guard_runtime(source) == source


@pytest.mark.parametrize("input_text", [
    "--new\n", "--new --lua-desync=sample", "--import=example\n--lua-desync=sample",
    "--template=example\n--lua-desync=sample", "--in-range=a --out-range=x\n--lua-desync=sample",
    "--lua-desync=sample\n" + pf.GATE,
])
def test_ambiguous_generation_aborts(input_text):
    with pytest.raises(ValueError):
        pf.guard_runtime(input_text)


def test_each_instance_owns_its_gate(tmp_path):
    paths = [pf.write_gate(str(tmp_path / f"circular-config.{instance}.runtime.txt"))
             for instance in ("general", "game")]
    assert paths[0] != paths[1]
    assert all(path.read_text(encoding="utf-8") == pf.LUA_GATE for path in paths)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("learning", [False, True])
def test_runner_attaches_gate_only_if_opted_in(env, monkeypatch, enabled, learning):
    cfg = set_app_config(monkeypatch, zapret_root=str(env.install), pass_first_enabled=enabled,
                         process_rules_enabled=False, probes_enabled=False, priors_enabled=False,
                         game_lock_enabled=False)
    monkeypatch.setattr("orch.core.orchestra_runner.get_app_config", lambda: cfg)
    runner = OrchestraRunner()
    runner.learning_enabled = learning
    source = Path(runner.config_path)
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(SOURCE, encoding="utf-8")
    text = Path(runner._write_runtime_config(None)).read_text(encoding="utf-8")
    assert runner.pass_first_enabled is enabled
    assert runner.pass_first_supported is True
    assert text.count(pf.GATE) == int(enabled)
    assert source.read_text(encoding="utf-8") == SOURCE
    gate_path = Path(runner.runtime_config_path).with_suffix(".pass-first.lua")
    assert gate_path.is_file() is enabled
    if enabled:
        assert text.index(gate_path.name) < text.index(pf.GATE)
        assert gate_path.read_text(encoding="utf-8") == pf.LUA_GATE
    else:
        assert text == build_orchestra_runtime_config(SOURCE)


@pytest.mark.parametrize("instance", (None, *DEFAULT_ENGINE_INSTANCES),
                         ids=("single", "general", "games"))
def test_real_runtime_including_rtt_probes_priors_and_instances(env, monkeypatch, instance):
    if not DONOR.is_file():
        pytest.skip("Build the release bundle to exercise its optional stock profile")
    cfg = set_app_config(monkeypatch, zapret_root=str(env.install), pass_first_enabled=True,
                         process_rules_enabled=True, probes_enabled=True, priors_enabled=True,
                         game_lock_enabled=True, direct_first_groups=("game",))
    monkeypatch.setattr("orch.core.orchestra_runner.get_app_config", lambda: cfg)
    runner = OrchestraRunner(instance=instance)
    root = Path(runner.lua_path)
    root.mkdir(exist_ok=True, parents=True)
    for name in (DONOR.name, "combined-detector.lua", "strategy-stats.lua", "zapret-lib.lua"):
        (root / name).write_bytes((DONOR.parent / name).read_bytes())
    learned = Path(runner.user_lua_path) / "learned-strategies.lua"
    text = Path(runner._write_runtime_config(str(learned), collect_rtt=True)).read_text(encoding="utf-8")
    assert text.index("learned-strategies.lua") < text.index("group_priors.lua")
    assert "--wf-raw-filter=" in text
    for block in text.split("--new"):
        if "--filter-udp=" in block:
            assert pf.GATE not in block
        if pf.GATE in block:
            assert "--filter-tcp=" in block
            assert next(line for line in block.splitlines() if line.startswith("--lua-desync=")) == pf.GATE
    if runner.learning_enabled:
        assert runner.pass_first_supported and runner.pass_first_enabled
        assert text.index("group_priors.lua") < text.index(".pass-first.lua") < text.index(pf.GATE)
        assert text.count(pf.GATE) == (3 if instance is None else 2)
        assert runner._rtt_ready
        assert runner._active_learning_layouts == layouts(DONOR.read_text("utf-8-sig"))
    else:
        assert runner.pass_first_supported is runner.pass_first_enabled is False
        assert pf.GATE not in text and ".pass-first.lua" not in text
        assert not runner._active_learning_layouts
        assert "--wf-tcp-in=" not in text
    assert (root / DONOR.name).read_bytes() == DONOR.read_bytes()


# Mimics only the host's data contract. The original plan is a counter: no
# imported network actions, no hooks, no daemon, no network stack calls.
STUB = r"""
VERDICT_PASS = 0
TH_FIN, TH_SYN, TH_RST = 1, 2, 4
function bitand(flags, bit) return (math.floor(flags / bit) % 2) * bit end
function execution_plan_cancel(ctx) ctx.cancelled = true end
reports = {}
function DLOG(message) reports[#reports+1] = message end
function conn(at, name, pid, port, ip)
    local track = {lua_state={}, hostname=name, t_start=at,
                   pos={dt=0, client={pdcounter=0}, server={pcounter=1,pdcounter=0}}}
    local target = {port=port or 443}
    ip = ip or 'abcd'
    if #ip == 16 then target.ip6=ip else target.ip=ip end
    return {track=track, pid=pid, target=target, dis={tcp={}}, profile_n=1, calls=0}
end
function packet(d, time, direction, payload, flags)
    d.outgoing = direction
    d.dis.payload = payload
    if d.dis.tcp then d.dis.tcp.th_flags = flags end
    if d.track then
        local pos = d.track.pos
        pos.dt = time - d.track.t_start
        local side = direction and pos.client or pos.server
        if payload and #payload > 0 then side.pdcounter = side.pdcounter + 1 end
    end
    local ctx = {}
    assert(orch_pass_first(ctx, d) == VERDICT_PASS)
    if not ctx.cancelled then d.calls = d.calls + 1 end
    return not ctx.cancelled
end
"""


@pytest.fixture(params=["luajit21", "lua54"])
def gate(request):
    runtime = pytest.importorskip("lupa." + request.param).LuaRuntime()
    runtime.execute(STUB)
    runtime.execute(pf.LUA_GATE)
    return runtime.globals()


def flow(gate, at, name="service.test", pid=42, port=443, ip="abcd"):
    return gate.conn(at, name, pid, port, ip)


def fail(gate, at=1, **values):
    d = flow(gate, at, **values)
    assert not gate.packet(d, at, True, "request", 0)
    assert not gate.packet(d, at + 1, False, "", 4)
    return d


def test_followup_only_one_new_matching_socket_and_no_reclassification(gate):
    d = fail(gate)
    assert not gate.packet(d, 3, True, "replay", 0)
    assert not gate.packet(flow(gate, 1.99), 4, True, "parallel", 0)
    assert not gate.packet(flow(gate, 2), 4, True, "timestamp tie", 0)
    retry = flow(gate, 4, name="SERVICE.TEST")
    # Control messages are not requests and do not consume the allowance.
    assert gate.packet(retry, 4, True, "", 2)
    assert gate.packet(retry, 5, True, "request", 0)
    assert gate.packet(retry, 95, False, "response", 0)
    assert gate.packet(retry, 96, False, "", 4)
    assert not gate.packet(flow(gate, 97), 97, True, "request", 0)


@pytest.mark.parametrize("change", [
    {"name": "other.test"}, {"pid": 7}, {"ip": "dcba"},
    {"port": 80}, {"ip": "abcd" * 4},
])
def test_allowance_scope(gate, change):
    fail(gate)
    assert not gate.packet(flow(gate, 3, **change), 3, True, "other", 0)
    assert gate.packet(flow(gate, 4), 4, True, "retry", 0)
    assert not gate.packet(flow(gate, 5), 5, True, "one shot only", 0)


def test_no_idle_window_or_rotation_for_successful_pass(gate):
    active = flow(gate, 1)
    assert not gate.packet(active, 1, True, "request", 0)
    assert not gate.packet(active, 2, False, "response", 0)
    assert not gate.packet(active, 9999, True, "new request", 0)
    assert not gate.packet(active, 10000, False, "response", 0)
    assert not gate.packet(flow(gate, 10001), 10001, True, "parallel", 0)
    assert not gate.packet(active, 10002, True, "pending", 0)
    assert not gate.packet(active, 10003, False, "", 4)
    assert gate.packet(flow(gate, 10004), 10004, True, "retry", 0)
    assert active.calls == 0


def test_late_reply_cancels_pending_allowance(gate):
    active = flow(gate, 1)
    assert not gate.packet(active, 1, True, "request", 0)
    fail(gate, 2)
    assert not gate.packet(active, 4, False, "response", 0)
    assert not gate.packet(flow(gate, 5), 5, True, "new", 0)


def test_no_failure_from_idle_retransmission_client_reset_fin_or_idle_server_close(gate):
    for i, (direction, flags, response) in enumerate([
        (True, 4, ""), (True, 1, ""), (False, 1, ""), (False, 4, "already answered")
    ]):
        now = i * 100 + 1
        d = flow(gate, now)
        for offset in range(10):
            assert not gate.packet(d, now + offset, True, "retransmit", 0)
        if response:
            assert not gate.packet(d, now + 15, False, response, 0)
        assert not gate.packet(d, now + 16, direction, "", flags)
        assert not gate.packet(flow(gate, now + 17), now + 17, True, "new", 0)
    d = flow(gate, 1000)
    assert not gate.packet(d, 1000, True, "request", 0)
    assert not gate.packet(flow(gate, 5000), 5000, True, "new", 0)


def test_expiry_and_known_pid_on_the_same_conntrack(gate):
    fail(gate)
    assert not gate.packet(flow(gate, 3), 2 + pf.RETRY_WINDOW_SEC + .1, True, "expired", 0)
    d = flow(gate, 30, pid=0, ip="a" * 16)
    assert gate.packet(d, 30, True, "", 2)
    d.pid = 42
    assert not gate.packet(d, 31, True, "request", 0)
    d.pid = 0
    assert not gate.packet(d, 32, False, "", 4)
    assert gate.packet(flow(gate, 33, ip="a" * 16), 33, True, "retry", 0)


def test_unknown_or_conflicting_pids_never_grant_a_retry(gate):
    unknown = flow(gate, 1, pid=0)
    assert gate.packet(unknown, 1, True, "request", 0)
    unknown.pid = 42
    assert gate.packet(unknown, 2, False, "", 4)
    assert not gate.packet(flow(gate, 3), 3, True, "new", 0)
    d = flow(gate, 4)
    assert not gate.packet(d, 4, True, "request", 0)
    d.pid = 7
    assert gate.packet(d, 5, False, "", 4)
    assert not gate.packet(flow(gate, 6), 6, True, "new", 0)


def test_uncertain_udp_midstream_and_malformed_records_keep_native_handler(gate):
    fail(gate)
    for kind in ("udp", "existing", "untracked", "damaged", "missing_name", "literal_ip", "no_peer", "pid", "profile"):
        d = flow(gate, 3)
        if kind == "udp":
            d.dis.tcp, d.dis.udp = None, True
        if kind == "existing":
            d.track.pos.client.pdcounter = 25
        if kind == "untracked":
            d.track = None
        if kind == "damaged":
            d.target.port = "bad"
        if kind == "missing_name":
            d.track.hostname = None
        if kind == "literal_ip":
            d.track.hostname_is_ip = True
        if kind == "no_peer":
            d.track.pos.server.pcounter = 0
        if kind == "pid":
            d.pid = 0
        if kind == "profile":
            d.profile_n = None
        assert gate.packet(d, 3, True, "message", 0)
        assert gate.packet(d, 4, False, "response", 0)
    assert gate.packet(flow(gate, 5), 5, True, "retry", 0)


def test_bounded_allowance_queue(gate):
    for i in range(pf.RETRY_CAPACITY + 1):
        fail(gate, name=f"host{i}.test")
    assert not gate.packet(flow(gate, 3, name="host0.test"), 3, True, "evicted", 0)
    assert gate.packet(flow(gate, 3, name="host1.test"), 3, True, "valid", 0)


def _reports(gate):
    return [gate.reports[i] for i in range(1, len(gate.reports) + 1)]


def test_discord_discovery_keeps_entire_normal_handler_no_success_invented(gate):
    for i in range(46):
        d = flow(gate, 1 + i / 100)
        d.dis.tcp, d.dis.udp = None, True
        assert gate.packet(d, 1 + i / 100, True, "x" * 74, 0)
    assert _reports(gate) == ["orch_pass_first: unsupported"]


def test_unknown_outcome_logged_not_counted_as_failure_or_success(gate):
    d = flow(gate, 1)
    assert not gate.packet(d, 1, True, "body", 0)
    assert not gate.packet(d, 17, True, "body", 0)
    assert not gate.packet(flow(gate, 18), 18, True, "body", 0)
    assert _reports(gate) == [
        "orch_pass_first: waiting", "orch_pass_first: unconfirmed", "orch_pass_first: waiting"
    ]


def test_diagnostics_record_real_transitions_without_payload_or_target(gate):
    d = fail(gate, name="private.test")
    other = flow(gate, 3, name="private.test")
    other.profile_n = 2
    assert not gate.packet(other, 3, True, "private data", 0)
    assert not gate.packet(other, 4, False, "peer data", 0)
    retry = flow(gate, 5, name="private.test")
    assert gate.packet(retry, 5, True, "private data", 0)
    assert gate.packet(retry, 6, False, "peer data", 0)
    assert not gate.packet(flow(gate, 7, name="private.test"), 7, True, "another request", 0)
    assert d.calls == 0
    assert _reports(gate) == [
        "orch_pass_first: waiting", "orch_pass_first: ready",
        "orch_pass_first: replied", "orch_pass_first: fallback",
    ]


@pytest.mark.parametrize("event", ["rst_with_data", "gap_in_peer_data", "rst_fin", "rst_syn"])
def test_peer_data_not_misclassified_as_unanswered_reset(gate, event):
    d = flow(gate, 1)
    assert not gate.packet(d, 1, True, "request", 0)
    if event == "gap_in_peer_data":
        d.track.pos.server.pdcounter += 1
    body = "data" if event == "rst_with_data" else ""
    flags = {"rst_fin": 5, "rst_syn": 6}.get(event, 4)
    assert not gate.packet(d, 2, False, body, flags)
    assert not gate.packet(flow(gate, 3), 3, True, "request", 0)
    assert "orch_pass_first: ready" not in _reports(gate)


@pytest.mark.parametrize("change", ["name", "profile", "target"])
def test_rediscovery_cannot_credit_another_services_reset(gate, change):
    d = flow(gate, 1)
    assert not gate.packet(d, 1, True, "request A", 0)
    assert not gate.packet(d, 2, False, "response A", 0)
    if change == "name":
        d.track.hostname = "unrelated.test"
    elif change == "profile":
        d.profile_n = 3
    else:
        d.target.ip = "dcba"
    gate.packet(d, 3, True, "request B", 0)
    assert gate.packet(d, 4, False, "", 4)
    assert not gate.packet(flow(gate, 5), 5, True, "new A", 0)
    assert "orch_pass_first: ready" not in _reports(gate)


def test_runtime_exception_does_not_cancel_normal_handler(gate):
    d = flow(gate, 1)
    d.dis.tcp.th_flags = 0
    d.track.t_start = "malformed"
    # Invoke directly: the host fixture also uses t_start to set the clock.
    ctx = gate.conn(0, "", 0, 0, "abcd")
    assert gate.orch_pass_first(ctx, d) == 0
    assert not ctx.cancelled
    assert _reports(gate) == ["orch_pass_first: error"]


def test_disabled_after_enabled_does_not_leave_even_a_stale_gate_reference(env, monkeypatch):
    cfg = set_app_config(monkeypatch, zapret_root=str(env.install), pass_first_enabled=True,
                         process_rules_enabled=False, probes_enabled=False, priors_enabled=False,
                         game_lock_enabled=False)
    monkeypatch.setattr("orch.core.orchestra_runner.get_app_config", lambda: cfg)
    runner = OrchestraRunner()
    source = Path(runner.config_path)
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(SOURCE, encoding="utf-8")
    enabled = Path(runner._write_runtime_config(None)).read_text(encoding="utf-8")
    assert pf.GATE in enabled
    cfg = set_app_config(monkeypatch, zapret_root=str(env.install), pass_first_enabled=False,
                         process_rules_enabled=False, probes_enabled=False, priors_enabled=False,
                         game_lock_enabled=False)
    disabled = Path(runner._write_runtime_config(None)).read_text(encoding="utf-8")
    assert runner.pass_first_enabled is False
    assert disabled == build_orchestra_runtime_config(SOURCE)
    assert ".pass-first.lua" not in disabled


def test_split_actual_profiles_pending_off_then_manual_restart(env, monkeypatch):
    """Same split roles as the deployed release; no network, no process launches."""
    from orch.core.engine_instances import effective_instance_specs, specs_from_config
    from orch.service.commands import OrchestraService
    from orch.service.events import EventBus

    if not DONOR.is_file():
        pytest.skip("Build the release bundle to exercise its optional stock profile")
    general, games = DEFAULT_ENGINE_INSTANCES
    cfg = set_app_config(monkeypatch, zapret_root=str(env.install), engines_enabled=True,
                         engine_instances=(general, replace(games, enabled=False)),
                         pass_first_enabled=False, probes_enabled=False, process_rules_enabled=False,
                         priors_enabled=False, game_lock_enabled=False)
    monkeypatch.setattr("orch.core.orchestra_runner.get_app_config", lambda: cfg)
    specs = effective_instance_specs(specs_from_config(cfg))
    runners = {s.name: OrchestraRunner(instance=s) for s in specs}
    runner = runners["general"]
    assert not runners["games"].instance.enabled
    service = OrchestraService(event_bus=EventBus())
    service._engines = SimpleNamespace(specs=specs, get_runner=runners.__getitem__)
    root = Path(runner.lua_path)
    root.mkdir(exist_ok=True, parents=True)
    for name in (DONOR.name, "combined-detector.lua", "strategy-stats.lua", "zapret-lib.lua"):
        (root / name).write_bytes((DONOR.parent / name).read_bytes())

    def generate(enabled):
        nonlocal cfg
        cfg = replace(cfg, pass_first_enabled=enabled)
        runner.running_process = None
        result = Path(runner._write_runtime_config(None)).read_bytes()
        runner.running_process = SimpleNamespace(poll=lambda: None)
        return result

    baseline = generate(False)
    assert service._pass_first_payload(False)["runtime"] == "off"
    guarded = generate(True)
    pending = service._pass_first_payload(False)
    assert pending["runtime"] == "on" and not pending["enabled"] and pending["restart_required"]
    assert pending["active_instances"] == {"general": True}
    before = baseline.split(b"--new")
    after = guarded.split(b"--new")
    assert len(before) == len(after)
    assert sum(b"--filter-udp" in b for b in before) == 7
    assert all(a == b for a, b in zip(before, after) if b"--filter-udp" in a)
    assert guarded.count(pf.GATE.encode()) == 2
    assert generate(False) == baseline
    active = service._pass_first_payload(False)
    assert active["runtime"] == "off" and not active["restart_required"]
    assert not runners["games"].is_running()
