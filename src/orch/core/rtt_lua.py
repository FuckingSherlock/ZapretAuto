"""Passive measurements in generated Lua copies, never the installed engine.

The quality detector owns the selected ID and original packet. The library
knows whether an action actually ran after filtering. Pass a packet-local
observer between them, without wrapping strategies or storing it in desync.
"""
from __future__ import annotations


def _once(source: str, old: str, new: str) -> str:
    if source.count(old) != 1:
        raise ValueError(f"unsupported RTT hook: {old[:64]}")
    return source.replace(old, new)


def render_library(source: str) -> str:
    for name in ("plan_instance_execute", "plan_instance_execute_preapplied"):
        declaration = f"function {name}(desync, verdict, instance)"
        source = _once(source, declaration, declaration[:-1] + ", orch_observe)")
    call = "return plan_instance_execute_preapplied(desync,verdict,instance)"
    source = _once(source, call, call[:-1] + ",orch_observe)")
    invoke = "verdict = verdict_aggregate(verdict,_G[instance.func](nil, desync))"
    return _once(source, invoke, invoke + """
\t\tif orch_observe and instance.func ~= "pass" then
\t\t\tpcall(orch_observe, instance)
\t\tend""")


def render_detector(source: str) -> str:
    marker = "function circular_quality(ctx, desync)"
    source = _once(source, marker, _OBSERVER + marker)
    marker = 'DLOG("circular_quality: current strategy " .. hrec.nstrategy)'
    source = _once(source, marker, marker + """
    local rtt_ok, rtt_action = pcall(orch_rtt_prepare, desync, hrec.nstrategy, is_success, is_failure, crec)
    if not rtt_ok then rtt_action = nil end""")
    call = "verdict = plan_instance_execute(desync, verdict, instance)"
    return _once(source, call, call[:-1] + ", rtt_action)")


_OBSERVER = r"""
-- Passive transport/discovery observations only. Never log payloads, transaction
-- identifiers, SSRCs, GUIDs or names. Conntrack owns the lifetime of this state.
local rtt_enabled, rtt_token = pcall(function() return os.getenv("ORCH_RTT_TOKEN") end)
rtt_enabled = rtt_enabled and type(rtt_token) == "string" and #rtt_token == 32
              and rtt_token:match("^[0-9a-f]+$")
local rtt_states = setmetatable({}, {__mode="k"})
local rtt_serial = 0

local function rtt_emit(flow, event, kind, us)
    DLOG(table.concat({"ORCH_RTT1", rtt_token, event, flow.id, flow.epoch,
         flow.family, flow.sid, flow.pair, flow.pid, kind or "none", us or 0}, " "))
end

local function rtt_u16(p, i)
    return p:byte(i) * 256 + p:byte(i+1)
end

local rak_magic = "\000\255\255\000\254\254\254\254\253\253\253\253\018\052\086\120"

local function rtt_transaction(family, p, outgoing)
    if type(p) ~= "string" then return end
    if family == "stun" then
        if #p < 20 or #p % 4 ~= 0 or rtt_u16(p,1) ~= (outgoing and 1 or 257)
           or rtt_u16(p,3) ~= #p-20 or p:sub(5,8) ~= "\033\018\164\066" then return end
        -- Check TLV framing including four-byte padding, not the contents.
        local i = 21
        while i <= #p do
            local size = rtt_u16(p, i+2)
            i = i + 4 + math.ceil(size/4)*4
        end
        if i == #p+1 then return "stun_binding", p:sub(9,20) end
    elseif family == "discord" then
        if #p ~= 74 or rtt_u16(p,1) ~= (outgoing and 1 or 2) or rtt_u16(p,3) ~= 70 then return end
        if outgoing then
            if p:sub(9) ~= string.rep("\0",66) then return end
        else
            local addr = p:sub(9,72):match("^([^%z]+)%z+$")
            if not addr or not pton(addr) or rtt_u16(p,73) == 0 then return end
        end
        return "discord_discovery", p:sub(5,8)
    elseif family == "unknown" then
        if outgoing then
            if #p ~= 33 or p:byte(1) ~= 1 or p:sub(10,25) ~= rak_magic then return end
        elseif #p < 35 or p:byte(1) ~= 28 or p:sub(18,33) ~= rak_magic
               or #p ~= 35 + rtt_u16(p,34) then return end
        return "raknet_ping", p:sub(2,9)
    end
end

local function rtt_pair(dis, outgoing)
    local src, dst = ntop(dis_ipsrc(dis)), ntop(dis_ipdst(dis))
    local sport, dport
    if dis.tcp then
        sport, dport = dis.tcp.th_sport, dis.tcp.th_dport
    else
        sport, dport = dis.udp.uh_sport, dis.udp.uh_dport
    end
    if not outgoing then
        src, dst, sport, dport = dst, src, dport, sport
    end
    return table.concat({dis.tcp and "tcp" or "udp", src, sport, dst, dport}, " ")
end

local function orch_rtt_prepare(d, sid, success, failure, crec)
    if not rtt_enabled then return end
    local key, family, dis = d.track.lua_state, d.arg.key, d.dis
    if not key then return end
    local state = rtt_states[key]
    local flow = state and state.flow
    if failure then
        if flow then
            state.flow = nil
            rtt_emit(flow, "fail")
        end
        return
    end
    if not flow and not d.outgoing then return end
    if not flow and dis.udp and family ~= "stun" and family ~= "discord" and family ~= "unknown" then return end
    local pid = d.pid or 0
    local pair = rtt_pair(dis, d.outgoing)
    if flow and (flow.family ~= family or flow.sid ~= sid or flow.pair ~= pair
            or (flow.pid ~= 0 and pid ~= 0 and flow.pid ~= pid)
            or (dis.tcp and (crec.retrans or 0) > 0)) then
        state.flow = nil
        rtt_emit(flow, "invalidate")
        flow = nil
    end
    local kind, tx, dt
    if dis.udp then
        kind, tx = rtt_transaction(family, dis.payload, d.outgoing)
        dt = d.track.pos.dt -- conntrack CLOCK_BOOT_OR_UPTIME, seconds
        if not kind or type(dt) ~= "number" or dt < 0 then return end
    elseif not dis.tcp or (crec.retrans or 0) > 0 then
        return
    end
    if not d.outgoing then
        if not flow then return end
        local us
        if kind then
            if flow.kind ~= kind or flow.tx ~= tx then return end
            flow.tx = nil -- consume once, even when timing or quality rejects it
            us = math.floor((dt - flow.dt) * 1000000 + 0.5)
            if not (us >= 1 and us <= 10000000) then return end
        end
        if success and not flow.ok then
            flow.ok = true
            rtt_emit(flow, "ok")
            if kind then rtt_emit(flow, "sample", kind, us) end
        end
        return
    end

    if not state then
        state = {epoch=0, seen={}, count=0}
        rtt_states[key] = state
    end
    if kind then
        -- Karn's rule, also across SID changes and filtered-out sends. Bound
        -- memory without evicting old IDs and mistaking a retry for a new ID.
        if state.seen[tx] then
            if flow and flow.tx == tx then
                state.flow = nil
                rtt_emit(flow, "invalidate")
            end
            return
        end
        if state.count >= 16 then return end
        state.seen[tx], state.count = true, state.count+1
    end
    if flow then return end

    -- Runs only inside the actual dispatch branch, after cutoff, payload and
    -- range filters. A compound plan may call more than one action per packet.
    return function(instance)
        if state.flow or tonumber(instance.arg.strategy) ~= sid then return end
        rtt_serial, state.epoch = rtt_serial+1, state.epoch+1
        state.flow = {id=rtt_serial, epoch=state.epoch, family=family, sid=sid,
                      pair=pair, pid=pid, kind=kind, tx=tx, dt=dt}
        rtt_emit(state.flow, "start")
    end
end

"""
