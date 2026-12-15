"""Opt-in trial for identifiable, bidirectionally observed TCP only.

Unsupported traffic stays on the unmodified plan, not a permanent early PASS.
Within an eligible trial only an observed reset of an unanswered request can
allow *one new connection* onto that plan. No active probes or synthetic
training successes. Only the generated, disposable runtime config is guarded.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile


RETRY_WINDOW_SEC = 15
RETRY_CAPACITY = 1024
GATE = "--lua-desync=orch_pass_first"
_NEW = re.compile(r"^--new(?:=\S+)?$")
_PROFILE = re.compile(r"(?:^|\s)--(?:new|template|import)(?=[=\s]|$)")
_ACTION = re.compile(r"(?:^|\s)--lua-desync(?=[=\s]|$)")
_RANGE = ("--in-range=", "--out-range=")
_PORTS = re.compile(r"[0-9]{1,5}(?:-[0-9]{1,5})?")
LOG_PREFIX = "LUA: orch_pass_first: "
REPORT_INTERVAL_SEC = 10
STATUS_TEXT = {
    "waiting": "TCP: первый запрос без изменений, ждём ответ.",
    "replied": "TCP: получены данные, остаёмся на Pass. Итог запроса неизвестен.",
    "unconfirmed": "TCP: ответ не подтверждён, оснований для повтора нет.",
    "ready": f"TCP: входящий сброс до ответа. Ждём новый запрос до {RETRY_WINDOW_SEC} с.",
    "fallback": "TCP: повтор передан штатному обработчику.",
    "unknown_pid": "TCP: владелец неизвестен, штатная обработка.",
    "untracked": "TCP: нельзя связать попытки, штатная обработка.",
    "unsupported": "Профиль вне Pass First, штатная обработка.",
    "error": "Ошибка определения режима, штатная обработка.",
}


def _ports(lines: list[str], prefix: str) -> list[tuple[int, int]]:
    """Only unambiguous positive port lists; never infer inbound from SYN/RST."""
    values = [line[len(prefix):] for line in lines if line.startswith(prefix)]
    if len(values) != 1:
        return []
    ranges = []
    for token in values[0].split(","):
        if not _PORTS.fullmatch(token):
            return []
        low, _, high = token.partition("-")
        start, end = int(low), int(high or low)
        if not 0 < start <= end <= 65535:
            return []
        ranges.append((start, end))
    return ranges


def _eligible(profile: list[str], coverage: list[list[tuple[int, int]]]) -> bool:
    options = [line.strip() for line in profile]
    if any(line.startswith("--filter-udp") for line in options):
        return False
    requested = _ports(options, "--filter-tcp=")
    return bool(requested) and all(
        any(a <= start and end <= b for a, b in direction)
        for start, end in requested for direction in coverage
    )


def _guard_profile(profile: list[str], coverage: list[list[tuple[int, int]]]) -> list[str]:
    """Keep the original plan intact; restore its default ranges after the gate."""
    first = next((i for i, line in enumerate(profile) if _ACTION.search(line)), None)
    if any(GATE in line for line in profile):
        raise ValueError("duplicate Pass First gate")
    if first is None or not _eligible(profile, coverage):
        return profile
    # nfqws.c resets each profile to payload=all, inbound=x, outbound=a.
    # Observe late TCP resets even past the original data-packet cutoff.
    options = [line.strip() for line in profile]
    at = next((i for i, line in enumerate(options[:first])
               if line.startswith((*_RANGE, "--payload="))), first)
    return [
        *profile[:at], "--in-range=a", "--out-range=a", "--payload=all",
        GATE, "--in-range=x", *profile[at:],
    ]


def guard_runtime(content: str) -> str:
    """Guard only pure TCP profiles with both capture directions configured.

    The shipped format is one option per line (some action lines are packed).
    Refuse ambiguous boundaries or templates rather than appear protected.
    """
    lines = content.splitlines()
    options = [line.strip() for line in lines]
    coverage = [_ports(options, prefix) for prefix in ("--wf-tcp-out=", "--wf-tcp-in=")]
    result: list[str] = []
    profile: list[str] = []
    for raw in lines:
        line = raw.strip()
        if _NEW.fullmatch(line):
            result.extend(_guard_profile(profile, coverage))
            profile = []
            result.append(raw)
        elif _PROFILE.search(line):
            raise ValueError("Pass First: unsupported packed or inherited profile")
        else:
            if re.search(r"\s--(?:in-range|out-range|payload|filter-tcp|filter-udp|wf-tcp-in|wf-tcp-out)(?=[=\s]|$)", line):
                raise ValueError("Pass First: packed range, capture or profile option")
            profile.append(raw)
    result.extend(_guard_profile(profile, coverage))
    if not any(_ACTION.search(line) for line in lines):
        raise ValueError("Pass First: no active Lua profile")
    return "\n".join(result) + "\n" if GATE in result else content


def with_gate_init(guarded: str, lua_arg: str) -> str:
    """Attach the script only when the final generated plan actually uses it."""
    lines = guarded.splitlines()
    if GATE not in lines:
        raise ValueError("Pass First: no eligible profile")
    last_init = max((i for i, line in enumerate(lines) if line.strip().startswith("--lua-init=")), default=0)
    lines.insert(last_init + 1, f"--lua-init=@{lua_arg}")
    return "\n".join(lines) + "\n"


def write_gate(runtime_config_path: str) -> Path:
    """One file per instance; an incomplete gate must never be published."""
    path = Path(runtime_config_path).with_suffix(".pass-first.lua")
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp") as tmp:
        temporary = Path(tmp.name)
    try:
        temporary.write_text(LUA_GATE, encoding="utf-8", newline="\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


# The engine executes a profile's Lua functions in order, until ctx->cancel.
# A PASS verdict alone is not enough: later actions would still be invoked.
LUA_GATE = f"""local WINDOW, LIMIT, REPORT = {RETRY_WINDOW_SEC}, {RETRY_CAPACITY}, {REPORT_INTERVAL_SEC}
""" + r"""
assert(type(execution_plan_cancel) == "function", "Pass First needs plan cancellation")
local pending, fifo, head, size = {}, {}, 1, 0
local reports = {}

-- A small closed vocabulary, rate-limited per event, never an address,
-- payload, hostname, PID or exception text. Logging cannot change a verdict.
local function report(kind, now)
    if not kind or type(DLOG) ~= "function" then return end
    local last = reports[kind]
    if last and (not now or now - last < REPORT) then return end
    reports[kind] = now or 0
    DLOG("orch_pass_first: " .. kind)
end

local function pop()
    local old = fifo[head]
    if pending[old.key] == old then pending[old.key] = nil end
    fifo[head] = nil
    head, size = head % LIMIT + 1, size - 1
end

local function expire(now)
    while size > 0 do
        local old = fifo[head]
        if pending[old.key] == old and now - old.at <= WINDOW then break end
        pop()
    end
end

local function remember(key, now)
    expire(now)
    if size == LIMIT then pop() end
    local item = {key = key, at = now}
    pending[key] = item
    fifo[(head + size - 1) % LIMIT + 1] = item
    size = size + 1
end

-- A binary address is already available in desync.target. Never broaden
-- a missing process to "PID 0" or merge different hostnames into a domain.
local function endpoint(d, owner)
    local t = d.target
    if not owner or not t or type(t.port) ~= "number" or t.port < 1 or t.port > 65535
       or t.port % 1 ~= 0 or type(d.profile_n) ~= "number"
       or d.profile_n < 1 or d.profile_n % 1 ~= 0 then return nil end
    local ip, family = t.ip or t.ip6, t.ip and 4 or 6
    if type(ip) ~= "string" or #ip ~= (family == 4 and 4 or 16) then return nil end
    local name = d.track.hostname
    if type(name) ~= "string" or #name == 0 or #name > 255 or d.track.hostname_is_ip then return nil end
    return owner .. "|" .. d.profile_n .. "|tcp" .. family .. "|" .. ip .. "|" .. t.port .. "|" .. name:lower()
end

local function normal(f, reason, now)
    -- If attribution arrives too late, never take over in mid-stream.
    f.normal = true
    return true, reason, now
end

local function existing_plan_allowed(d)
    local tcp = d.dis and d.dis.tcp
    local tr = d.track
    if not tcp or d.dis.udp then return true, "unsupported" end
    if not tr or not tr.lua_state or not tr.pos then return true, "untracked" end
    local pos = tr.pos
    if not pos.client or not pos.server or not tr.t_start or not pos.dt or pos.dt < 0
       or type(tcp.th_flags) ~= "number" then return true, "untracked" end
    local now = tr.t_start + pos.dt
    local f = tr.lua_state.orch_pass_first
    if not f then
        f = {}
        tr.lua_state.orch_pass_first = f
    end
    if f.normal then return true end
    if f.closed then return false end
    -- PID may be unavailable on SYN and again on the final packet.
    if type(d.pid) == "number" and d.pid > 0 and d.pid % 1 == 0 then
        if f.pid and f.pid ~= d.pid then
            return normal(f, "unknown_pid", now)
        end
        f.pid = d.pid
    end
    -- A retry is pinned for the whole connection. Its own failure does not
    -- grant another exception, and old locks can never change a passing flow.
    local flags = tcp.th_flags
    local data = type(d.dis.payload) == "string" and #d.dis.payload > 0
    -- The host can rediscover a profile/hostname without replacing lua_state.
    -- Do not credit another service's reset (or reply) to the original key.
    if f.key and (f.profile ~= d.profile_n or f.name ~= tr.hostname or tr.hostname_is_ip
        or (bitand(flags, TH_RST) ~= 0 and endpoint(d, f.pid) ~= f.key)) then
        return normal(f, "untracked", now)
    end
    if not f.key then
        -- Until there is data there is no request to guard. A control
        -- packet does not arm a fallback or consume somebody else's retry.
        if not data then return true end
        if not f.pid then return normal(f, "unknown_pid", now) end
        if d.outgoing ~= true or pos.client.pdcounter ~= 1 or pos.server.pdcounter ~= 0
           or not pos.server.pcounter or pos.server.pcounter < 1
           or bitand(flags, TH_RST) ~= 0 or bitand(flags, TH_FIN) ~= 0 then
            return normal(f, "untracked", now)
        end
        f.key = endpoint(d, f.pid)
        if not f.key then return normal(f, "untracked", now) end
        f.profile, f.name = d.profile_n, tr.hostname
        expire(now)
        local item = pending[f.key]
        if item and tr.t_start > item.at and now - item.at <= WINDOW then
            pending[f.key] = nil
            return normal(f, "fallback", now)
        end
    end
    if bitand(flags, TH_RST) ~= 0 then
        f.closed = true
        if d.outgoing == false and not data and f.waiting
           and bitand(flags, TH_SYN) == 0 and bitand(flags, TH_FIN) == 0
           and pos.server.pdcounter == f.responses then
            remember(f.key, now)
            return false, "ready", now
        end
        return false, f.waiting and "unconfirmed" or nil, now
    end
    if bitand(flags, TH_FIN) ~= 0 then
        f.closed = true
        return false, f.waiting and "unconfirmed" or nil, now
    end
    if not data then return false end
    if d.outgoing == true then
        if not f.waiting then
            f.waiting, f.responses = now, pos.server.pdcounter
            return false, "waiting", now
        elseif now - f.waiting >= WINDOW then
            -- Silence is not a socket error. A later packet can report
            -- uncertainty, but elapsed time alone never grants a retry.
            return false, "unconfirmed", now
        end
    elseif d.outgoing == false then
        -- Peer application data means transport replied, not that the
        -- application/game accepted anything. No strategy SUCCESS is emitted.
        pending[f.key] = nil
        if f.waiting then
            f.waiting = nil
            return false, "replied", now
        end
    end
    return false
end

function orch_pass_first(ctx, desync)
    local ok, allow, kind, now = pcall(existing_plan_allowed, desync)
    if not ok then allow, kind, now = true, "error", nil end
    if kind then pcall(report, kind, now) end
    if allow == false then execution_plan_cancel(ctx) end
    return VERDICT_PASS
end
"""
