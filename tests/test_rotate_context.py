"""Rotation attribution is packet-local, separate from the learning caches."""
import pytest

from orch.core.log_parser import EventType, LogParser


ROTATE = "LUA: circular_quality: rotate to strategy 2 [#1:0/1(0%)]"
HEADER = "packet: id=0 len=82 inbound IPv6=0"
IP = "IP4: 203.0.113.42 => 192.168.1.2 proto=tcp ttl=64 sport=80 dport=51000 flags=PA"
CACHE3 = "using cached desync profile 3 (noname)"
DPI = "dpi desync src=203.0.113.42:80 dst=192.168.1.2:51000 track_direction=in connection_proto=http"
KEY = "LUA: automate: host record key 'autostate.http.cdn.alpha.test'"
FAIL = "LUA: slm_quality: [http] cdn.alpha.test strat=1 FAIL 0/1"


def result(parser, *rows, rotate=ROTATE):
    for line in rows:
        parser.parse_line(line)
    event = parser.parse_line(rotate)
    assert event.event_type == EventType.ROTATE
    assert event.strategy == 2
    return event.hostname, event.ip, event.l7proto


def test_shared_ip_and_packet_id_reuse_do_not_leak_domains_or_protocols():
    parser = LogParser()
    parser.parse_line("LUA: strategy-stats: APPLIED alpha.test [http] = strategy 1")
    assert result(parser, HEADER, IP, CACHE3, DPI, KEY, FAIL) == ("alpha.test", None, "http")
    assert result(parser, HEADER, IP, CACHE3, DPI, FAIL.replace("alpha", "beta")) == ("beta.test", None, "http")
    assert result(parser, HEADER, IP, CACHE3, DPI) == (None, "203.0.113.42", "http")
    assert result(parser, HEADER, IP, CACHE3) == (None, "203.0.113.42", "unknown")
    assert result(parser, HEADER, CACHE3) == (None, None, "unknown")
    assert parser.get_applied_strategy("alpha.test", "http") == 1
    assert parser.last_applied == {("alpha.test", "http"): 1}


def test_interrupted_failure_never_attaches_to_other_packet_even_on_same_ip():
    parser = LogParser()
    second = HEADER.replace("id=0", "id=1")
    assert result(parser, HEADER, IP, CACHE3, DPI, KEY, FAIL, second, IP, CACHE3) == (
        None, "203.0.113.42", "unknown"
    )
    assert result(parser, HEADER, IP, DPI, KEY, FAIL, second, IP, DPI,
                  KEY.replace("alpha", "beta"), FAIL.replace("alpha", "beta")) == (
        "beta.test", None, "http"
    )
    # A late end marker leaves no trustworthy active frame for an untagged rotation.
    assert result(parser, HEADER, IP, DPI, KEY, FAIL, second, IP, DPI, "packet: id=0 drop") == (
        None, None, "unknown"
    )


@pytest.mark.parametrize("delimiter", [
    "packet: id=0 reinject unmodified", "packet: id=0 reinject modified len 99 => 120",
    "packet: id=0 drop", "packet: id=truncated", "windivert initialized",
    "=== Orchestra Debug Log Started 2026-01-01 10:00:00 ===",
])
def test_packet_or_session_end_discards_every_hint(delimiter):
    assert result(LogParser(), HEADER, IP, CACHE3, DPI, KEY, FAIL, delimiter) == (None, None, "unknown")


def test_reset_and_unframed_input_have_no_implicit_target():
    parser = LogParser()
    for line in HEADER, IP, CACHE3, DPI, KEY, FAIL:
        parser.parse_line(line)
    parser.reset()
    assert result(parser) == (None, None, "unknown")
    assert result(parser, FAIL, "LUA: automate: failure counter 1/1") == (None, None, "unknown")


@pytest.mark.parametrize("tag, raw, expected", [
    ("tls", "www.alpha.test", "alpha.test"),
    ("quic", "cdn.beta.test", "beta.test"),
    ("stun", "google stun", "google stun"),
    ("discord", "discord voice", "discord voice"),
    ("unknown", "udp 203.0.113.42", "203.0.113.42"),
    ("unknown", "udp 2001:db8::123", "2001:db8::123"),
    ("udp", "198.51.100.7", "198.51.100.7"),
    ("dns", "resolver.test", "resolver.test"),
    ("wireguard", "service label", "service label"),
])
def test_explicit_tag_and_key_win_over_profile_number(tag, raw, expected):
    parser = LogParser()
    rows = (HEADER, "using cached desync profile 1 (noname)",
            f"LUA: automate: host record key 'autostate.{tag}.{raw}'",
            f"LUA: slm_quality: [{tag}] {raw} strat=1 FAIL 0/1",
            "LUA: automate: failure counter 1/1",
            "LUA: circular_quality: skipping BLOCKED strategy 4")
    assert result(parser, *rows) == (expected, None, tag)
    # The association is consumed once, not reused by other rotations in the frame.
    assert result(parser) == (None, None, "unknown")


def test_unlabelled_failure_does_not_inherit_protocol_from_learning_cache():
    parser = LogParser()
    parser.host_to_proto["alpha.test"] = "tls"
    untagged = FAIL.replace("[http] ", "")
    assert result(parser, HEADER, IP, DPI, untagged) == ("alpha.test", None, "http")
    assert result(parser, HEADER, IP, untagged) == ("alpha.test", None, "unknown")


@pytest.mark.parametrize("interruption", [
    "LUA: slm_quality: [http] cdn.beta.test strat=1 FAIL 0/1",
    "LUA: slm_quality: [tls] cdn.alpha.test strat=1 FAIL 0/1",
    "LUA: slm_quality: [http] cdn.beta.test strat=1 SUCCESS 1/1",
    "LUA: automate: host record key unavailable",
    "LUA: circular_quality: current strategy 1",
    "LUA: strategy-stats: APPLIED beta.test [tls] = strategy 1",
])
def test_ambiguous_or_interrupted_activation_falls_back_to_packet_only(interruption):
    assert result(LogParser(), HEADER, IP, DPI, KEY, FAIL, interruption) == (None, "203.0.113.42", "http")


def test_explicit_controller_in_same_packet_replaces_prior_controller():
    assert result(LogParser(), HEADER, IP, DPI, KEY, FAIL, KEY.replace("alpha", "beta"),
                  FAIL.replace("alpha", "beta")) == ("beta.test", None, "http")
    assert result(LogParser(), HEADER, IP, DPI, KEY) == ("alpha.test", None, "http")


def test_outbound_ipv6_and_legacy_rotate_without_profile_guess():
    assert result(LogParser(), "packet: id=4 len=88 outbound IPv6=1",
                  "IP6: 2001:db8::11 => 2001:db8::55 proto=udp",
                  "using cached desync profile 1 (noname)",
                  rotate="LUA: circular: rotate strategy to 2") == (None, "2001:db8::55", "unknown")


def test_separate_runner_streams_keep_independent_contexts():
    a, b = LogParser(), LogParser()
    for line in HEADER, IP, DPI, KEY, FAIL:
        a.parse_line(line)
        b.parse_line(line.replace("alpha", "beta"))
    assert result(b) == ("beta.test", None, "http")
    assert result(a) == ("alpha.test", None, "http")


def test_bracketed_ipv6_desync_supersedes_stale_target_without_changing_learner_contract():
    parser = LogParser()
    for line in "packet: id=1 len=60 inbound IPv6=1", "IP6: 2001:db8::11 => fd00::1 proto=tcp", FAIL:
        parser.parse_line(line)
    assert parser.parse_line(
        "dpi desync src=[2001:db8::22]:80 dst=[fd00::1]:59001 track_direction=in "
        "fixed_direction=in connection_proto=http payload_type=http_reply"
    ) is None
    assert result(parser) == (None, "2001:db8::22", "http")
    assert result(parser, HEADER, IP, DPI, KEY, FAIL, "dpi desync src=truncated") == (None, None, "unknown")
