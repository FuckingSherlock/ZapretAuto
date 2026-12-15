"""Engine stdout -> real parser -> journal callback; no subprocess or persistent state."""
import io
import re
from unittest.mock import MagicMock, call

from orch.core import orchestra_runner
from orch.core.log_parser import EventType


ROTATE = "LUA: circular_quality: rotate to strategy 2 [#1:0/1(0%)]"
COUNTER = "LUA: automate: failure counter 1/1"


def _journal(monkeypatch, rows):
    runner = MagicMock()
    runner.debug_log_path = None
    runner.learning_enabled = True
    runner.auto_restart_on_discord_fail = False
    runner._should_ignore_orchestra_event.return_value = False
    runner._is_startup_phase.return_value = False
    runner.stop_event.is_set.return_value = False
    runner.running_process.poll.return_value = None
    runner.running_process.stdout = io.StringIO("\n".join(rows) + "\n")
    runner._attach_locked_use.side_effect = lambda text, *_: text
    runner.locked_manager.strategy_history = {}
    messages = []
    runner.output_callback = messages.append
    diagnostics = MagicMock()
    monkeypatch.setattr(orchestra_runner, "log", diagnostics)

    orchestra_runner.OrchestraRunner._read_output(runner)

    diagnostics.assert_not_called()  # _read_output catches and logs exceptions
    assert all(re.match(r"^\[\d{2}:\d{2}:\d{2}\] ", msg) for msg in messages)
    return [msg[11:] for msg in messages], runner


def test_http_304_profile_three_rotation_preserves_each_failure(monkeypatch):
    rows, expected, hosts = [], [], []
    for packet, ip, fqdn in [
        (101, "192.0.2.11", "crl.alpha.test"),
        (102, "198.51.100.22", "ctldl.beta.test"),
        (103, "203.0.113.33", "ocsps.gamma.test"),
    ]:
        key = fqdn.split(".", 1)[1]
        hosts.append(key)
        rows.extend([
            f"packet: id={packet} len=245 inbound IPv6=0",
            f"IP4: {ip} => 192.168.1.2 proto=tcp ttl=57 sport=80 dport=59001 flags=PA",
            "using cached desync profile 3 (noname)",
            f"dpi desync src={ip}:80 dst=192.168.1.2:59001 track_direction=in connection_proto=http",
            f"LUA: automate: host record key 'autostate.http.{fqdn}'",
            "LUA: combined_failure_detector: HTTP STATUS 304 (not 2xx = failure)",
            f"LUA: slm_quality: [http] {fqdn} strat=1 FAIL 0/1",
            COUNTER,
            ROTATE,
            "LUA: circular_quality: current strategy 2",
        ])
        expected.extend([
            f"[HTTP] ✗ FAIL: {key}:80 strategy=1 (0/1)",
            f"[HTTP] 🔄 Strategy rotated to 2 ({key})",
        ])

    actual, runner = _journal(monkeypatch, rows)
    assert actual == expected
    assert runner.locked_manager.increment_history.call_args_list == [
        call(key, 1, is_success=False) for key in hosts
    ]
    assert [(c.args[0].event_type, c.args[0].hostname, c.args[0].strategy)
            for c in runner._learning_order_stats.observe.call_args_list] == [
        (EventType.FAIL, key, 1) for key in hosts
    ]


def test_rotation_without_packet_has_no_invented_host_or_protocol(monkeypatch):
    actual, runner = _journal(monkeypatch, [ROTATE])
    assert actual == ["[UNKNOWN] 🔄 Strategy rotated to 2"]
    runner._learning_order_stats.observe.assert_not_called()
    runner.locked_manager.increment_history.assert_not_called()


def test_discord_rotation_keeps_multiword_key_not_transport_ip(monkeypatch):
    actual, runner = _journal(monkeypatch, [
        "packet: id=104 len=70 outbound IPv6=0",
        "IP4: 192.168.1.2 => 203.0.113.44 proto=udp ttl=64 sport=51001 dport=50000",
        "using cached desync profile 5 (noname)",
        "dpi desync src=192.168.1.2:51001 dst=203.0.113.44:50000 track_direction=out connection_proto=unknown",
        "LUA: slm_quality: [discord] discord voice strat=1 FAIL 0/1",
        COUNTER,
        ROTATE,
    ])
    assert actual == [
        "[DISCORD] ✗ FAIL: discord voice strategy=1 (0/1)",
        "[DISCORD] 🔄 Strategy rotated to 2 (discord voice)",
    ]
    runner.locked_manager.increment_history.assert_called_once_with("discord voice", 1, is_success=False)


def test_unknown_fallback_ip_and_dns_have_no_invented_tls_label(monkeypatch):
    actual, runner = _journal(monkeypatch, [
        "packet: id=1 len=45 inbound IPv6=0",
        "IP4: 203.0.113.42 => 192.168.1.2 proto=udp ttl=58 sport=1000 dport=59001",
        "using cached desync profile 1 (noname)",
        ROTATE, "packet: id=1 reinject unmodified",
        "packet: id=2 len=60 outbound IPv6=0",
        "LUA: slm_quality: [dns] beta.test strat=1 FAIL 0/1",
        COUNTER, ROTATE,
    ])
    assert actual == [
        "[UNKNOWN] 🔄 Strategy rotated to 2 (203.0.113.42)",
        "[DNS] ✗ FAIL: beta.test strategy=1 (0/1)",
        "[DNS] 🔄 Strategy rotated to 2 (beta.test)",
    ]
    runner.locked_manager.increment_history.assert_called_once_with("beta.test", 1, is_success=False)
