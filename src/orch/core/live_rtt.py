"""Private per-launch RTT stream. Never infer timings from debug line arrival."""
from __future__ import annotations

import hashlib
import ipaddress
import math
import ntpath
import re
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from statistics import median

import psutil

from orch.core.locked_strategies_manager import TCP_ASKEYS
from orch.infra import storage
from orch.infra.logger import log

MARKER = "ORCH_RTT1"
TOKEN_ENV = "ORCH_RTT_TOKEN"
_UDP_KINDS = {"stun": "stun_binding", "discord": "discord_discovery", "unknown": "raknet_ping"}
_MAX_FLOWS = 512
_MAX_TCP = 64
_POLL = 0.15
_TCP_WINDOW = 2.0
_GRACE = 30.0
_LINE = re.compile(
    r"LUA: ORCH_RTT1 ([0-9a-f]{32}) (start|ok|fail|invalidate|sample) "
    r"([1-9][0-9]{0,15}) ([1-9][0-9]{0,15}) ([a-z0-9_]{1,32}) ([1-9][0-9]{0,7}) "
    r"(tcp|udp) ([a-fA-F0-9:.]{2,45}) ([1-9][0-9]{0,4}) "
    r"([a-fA-F0-9:.]{2,45}) ([1-9][0-9]{0,4}) (0|[1-9][0-9]{0,9}) "
    r"([a-z_]{1,24}) (0|[1-9][0-9]{0,7})"
)


@dataclass(frozen=True, slots=True)
class _Identity:
    epoch: int
    family: str
    sid: int
    fingerprint: str
    proto: str
    version: int
    local_ip: str
    local_port: int
    remote_ip: str
    remote_port: int
    pid: int

    @property
    def endpoints(self):
        return self.local_ip, self.local_port, self.remote_ip, self.remote_port


@dataclass(slots=True)
class _Flow:
    identity: _Identity
    started: float
    success: bool = False
    samples: list[float] = field(default_factory=list)
    process: str | None = None
    handle: object | None = None
    next_poll: float = 0

    def result(self):
        i = self.identity
        kind = "tcp_estats" if i.proto == "tcp" else _UDP_KINDS[i.family]
        # Never persist raw addresses, ports, PIDs, image paths or flow IDs.
        parts = (kind, i.proto, i.remote_ip, str(i.remote_port), self.process or "")
        bucket = hashlib.sha256("\0".join(parts).encode("utf-8", "replace")).hexdigest()
        return i.family, i.fingerprint, bucket, float(median(self.samples))


def _process_name(pid: int) -> str:
    if pid:
        try:
            return ntpath.basename(psutil.Process(pid).name()).casefold()
        except (psutil.Error, OSError, ValueError, OverflowError):
            pass
    return ""


def _provider():
    try:
        from orch.infra.tcp_rtt import TcpRttProvider

        return TcpRttProvider()
    except Exception:
        return None


class LiveRtt:
    """A single reader updates bounded flow state; only the worker touches IP Helper.

    The reader never queues unbounded work or drops a cancellation behind a full
    queue. A launch has its own token, monotone flow counter and layout snapshot.
    The worker never writes an in-flight poll result directly to storage.
    """

    def __init__(self, layouts, *, provider=None):
        self.token = secrets.token_hex(16)
        self._layouts = {family: dict(ids) for family, ids in layouts.items()}
        self._provider = provider if provider is not None else _provider()
        self._flows: dict[int, _Flow] = {}
        self._highest_id = 0
        self._pending = deque()
        self._lock = threading.Lock()
        self._closing = threading.Lock()
        self._wake = threading.Event()
        self._worker = None
        self._closed = False

    def observe(self, line: str) -> None:
        match = _LINE.fullmatch(line)
        if not match or not secrets.compare_digest(match[1], self.token):
            return
        (_, event, flow, epoch, family, sid, proto, local_ip, lp, remote_ip, rp,
         pid, kind, us) = match.groups()
        fingerprint = self._layouts.get(family, {}).get(int(sid))
        if not fingerprint or not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
            return
        if proto == "tcp":
            if family not in TCP_ASKEYS or self._provider is None:
                return
        elif family not in _UDP_KINDS:
            return
        if event == "sample":
            # TCP timing can only come from the trusted local provider.
            if proto != "udp" or kind != _UDP_KINDS[family] or not 0 < int(us) <= 10_000_000:
                return
        elif kind != "none" or us != "0":
            return
        try:
            local, remote = ipaddress.ip_address(local_ip), ipaddress.ip_address(remote_ip)
        except ValueError:
            return
        if (local.version != remote.version or max(int(lp), int(rp)) > 65535
                or int(pid) > 0xFFFFFFFF or local.is_unspecified or remote.is_unspecified
                or local.is_multicast or remote.is_multicast):
            return
        identity = _Identity(int(epoch), family, int(sid), fingerprint, proto, local.version,
                             str(local), int(lp), str(remote), int(rp), int(pid))
        fid = int(flow)
        with self._lock:
            if self._closed:
                return
            if event == "start":
                if fid <= self._highest_id:
                    return
                self._highest_id = fid
                now = time.monotonic()
                if proto == "tcp":
                    # Supersede a still-connecting tuple before it can bind to
                    # the replacement's socket (including a same-PID reopen).
                    active = 0
                    for old_id, previous in list(self._flows.items()):
                        if previous.identity.proto != "tcp":
                            continue
                        if previous.identity.endpoints == identity.endpoints:
                            del self._flows[old_id]
                        elif now - previous.started < _TCP_WINDOW:
                            active += 1
                    if active >= _MAX_TCP:
                        return
                if len(self._flows) >= _MAX_FLOWS or len(self._pending) >= _MAX_FLOWS:
                    return
                self._flows[fid] = _Flow(identity, now)
                if self._worker is None:
                    self._worker = threading.Thread(target=self._run, name="orch-live-rtt", daemon=True)
                    self._worker.start()
                self._wake.set()
                return
            state = self._flows.get(fid)
            if state is None or state.identity != identity:
                return
            if event in ("fail", "invalidate"):
                del self._flows[fid]
            elif event == "ok":
                state.success = True
            elif event == "sample" and len(state.samples) < 9:
                state.samples.append(int(us) / 1000)

    def _poll(self, state: _Flow) -> None:
        # No reader lock around process lookup or Windows system calls. A
        # cancellation detaches the state; its results then go nowhere.
        i = state.identity
        if i.proto == "udp":
            state.process = _process_name(i.pid)
            return
        now = time.monotonic()
        if now < state.next_poll or now - state.started >= _TCP_WINDOW or len(state.samples) >= 5:
            return
        state.next_poll = now + _POLL
        try:
            if state.handle is None:
                # The first packet can precede ESTABLISHED. Retry only within
                # this flow's short capture window; never rebind a live handle.
                state.handle = self._provider.begin(
                    i.version, i.local_ip, i.local_port, i.remote_ip, i.remote_port, i.pid or None,
                )
                if state.handle is not None:
                    state.process = _process_name(state.handle.pid)
                return
            value = self._provider.sample(state.handle)
            if type(value) in (float, int) and math.isfinite(value) and 0 < value <= 60_000:
                state.samples.append(float(value))
        except Exception:
            # Telemetry is optional; do not expose endpoints via exception text.
            state.next_poll = math.inf

    def _persist(self) -> bool:
        while self._pending:
            try:
                # False means rejected/capacity-limited, not a transient failure.
                storage.record_learning_rtt(*self._pending[0])
            except Exception:
                return False
            self._pending.popleft()
        return True

    def _run(self) -> None:
        retry = 0
        while True:
            self._wake.clear()
            now = time.monotonic()
            with self._lock:
                closing = self._closed
                poll, completed = [], []
                for fid, state in list(self._flows.items()):
                    if closing or now - state.started >= _GRACE:
                        del self._flows[fid]
                        if state.success and state.samples:
                            completed.append(state)
                    elif state.identity.proto == "tcp" and now - state.started >= _TCP_WINDOW:
                        # No future event can supply a missing TCP measurement.
                        state.handle = None
                        if not state.samples:
                            del self._flows[fid]
                    elif state.identity.proto == "tcp" or state.process is None:
                        poll.append(state)
                idle = not self._flows and not completed and not self._pending
            for state in completed:
                if len(self._pending) >= _MAX_FLOWS:
                    break
                if state.process is None:
                    state.process = _process_name(state.identity.pid)
                self._pending.append(state.result())
            if closing:
                return
            for state in poll:
                if self._closed:
                    break
                self._poll(state)
            if now >= retry and not self._persist():
                retry = now + 5.0
            self._wake.wait(None if idle else _POLL)

    def close(self) -> bool:
        """EOF/reset barrier: no old worker can write after a successful close."""
        with self._closing:
            with self._lock:
                self._closed = True
                self._wake.set()
            if self._worker is not None:
                self._worker.join(timeout=2.0)
                if self._worker.is_alive():
                    return False
            if self._flows or not self._persist():
                log("Unable to persist live RTT statistics", "ERROR")
                return False
            return True
