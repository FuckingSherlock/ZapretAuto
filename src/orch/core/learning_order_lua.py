"""Build disposable ordered Lua copies in user/lua; never modify the engine payload.

The donor calls plan_instance_execute by canonical ID, not text position. Change
only fresh selection and transitions in circular_quality, before its wrappers
capture that function. Validate all insertion points before changing the config.
"""
from __future__ import annotations

import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from orch.core import rtt_lua
from orch.core.learning_order import SECTION_ORDER, Layout, runtime_orders
from orch.infra import storage
from orch.infra.logger import log

_LIB = "zapret-lib.lua"
_DETECTOR = "combined-detector.lua"
_PRELOAD = "strategy-stats.lua"

_LUA = """
-- Canonical IDs, never ranks. Explicit locks and direct probes bypass this picker.
ORCH_LEARNING_ORDER = {
%s
}
local function orch_pick(order, key, host, skip_pass, previous)
    local candidate = previous and order[previous] or order.first
    for _ = 1, order.count do
        if not (skip_pass and candidate == 1) and not slm_is_blocked(key, host, candidate) then
            return candidate
        end
        candidate = order[candidate]
    end
    return previous or order.first -- no eligible strategy; never spin
end

"""

# The Lua preloader otherwise sets #2 before circular_quality even sees a new
# skip-pass target. Defer that case to the ranked detector. Real locks still win.
_SKIP = "if skip_pass and not skip_pass_applied[hostname] then"
_SKIP_RANKED = "if skip_pass and not skip_pass_applied[hostname] and not ORCH_LEARNING_ORDER[askey] then"


def _replace(text, old, new, expected=1):
    if text.count(old) != expected:
        raise ValueError(f"unsupported learning order hook: {old[:64]}")
    return text.replace(old, new)


def render_detector(source: str, orders: dict[str, list[int]]) -> str:
    rows = []
    for key, ids in sorted(orders.items()):
        if key not in storage.ORCHESTRA_ASKEYS or sorted(ids) != list(range(1, len(ids) + 1)) or not ids:
            raise ValueError("invalid trial permutation")
        following = dict(zip(ids, ids[1:] + ids[:1]))
        links = ",".join(str(following[i]) for i in range(1, len(ids) + 1))
        rows.append(f'  ["{key}"]={{first={ids[0]},count={len(ids)},{links}}},')

    marker = "function circular_quality(ctx, desync)"
    if source.count(marker) != 1:
        raise ValueError("unsupported circular_quality entry point")
    before, body = source.split(marker)
    init = "if not hrec.nstrategy then"
    body = _replace(body, init, """local order = ORCH_LEARNING_ORDER[desync.arg.key]
    if order and order.count ~= hrec.ctstrategy then order = nil end
    local function pick(previous)
        return orch_pick(order, desync.arg.key, hostkey, skip_pass, previous)
    end
    if order and (not hrec.nstrategy or (skip_pass and hrec.nstrategy == 1)) then
        hrec.nstrategy = pick(nil)
    elseif not hrec.nstrategy then""")
    # For blocked locks and auto-unlock, keep the donor's reset and follow
    # the same eligible sequence as on ordinary failure.
    body = _replace(body, "hrec.nstrategy = next_strat", "hrec.nstrategy = order and pick(locked) or next_strat")
    body = _replace(body, "hrec.nstrategy = (locked % hrec.ctstrategy) + 1",
                    "hrec.nstrategy = order and pick(locked) or (locked % hrec.ctstrategy) + 1")
    body = _replace(body, "hrec.nstrategy = 2", "hrec.nstrategy = order and pick(nil) or 2", 4)
    body = _replace(body, "hrec.nstrategy = (hrec.nstrategy % hrec.ctstrategy) + 1",
                    "hrec.nstrategy = order and pick(hrec.nstrategy) or (hrec.nstrategy % hrec.ctstrategy) + 1")
    return before + (_LUA % "\n".join(rows)) + marker + body


def _write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    out = NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8", newline="\n")
    try:
        with out:
            out.write(text)
        os.replace(out.name, path)
    finally:
        Path(out.name).unlink(missing_ok=True)


def apply_order(runner, source: str, layout: Layout, *, rtt=False, learning=True) -> tuple[str, bool]:
    """Wire runtime copies at original init positions; bool means ranked, not instrumented."""
    orders = runtime_orders(layout, storage.get_json_section(SECTION_ORDER, {})) if learning else {}
    lua = Path(runner.lua_path)
    generated = {}
    if orders:
        generated[_DETECTOR] = render_detector((lua / _DETECTOR).read_text(encoding="utf-8-sig"), orders)
        generated[_PRELOAD] = _replace((lua / _PRELOAD).read_text(encoding="utf-8-sig"), _SKIP, _SKIP_RANKED)
    if rtt:
        try:
            detector = generated.get(_DETECTOR) or (lua / _DETECTOR).read_text(encoding="utf-8-sig")
            observed = {
                **generated,
                _LIB: rtt_lua.render_library((lua / _LIB).read_text(encoding="utf-8-sig")),
                _DETECTOR: rtt_lua.render_detector(detector),
            }
            return _wire(runner, source, observed), bool(orders)
        except (OSError, ValueError) as exc:
            # Unsupported donor or unwritable copy: retain the original trial order.
            log(f"RTT disabled for this runtime: {exc}", "WARNING")
    return (_wire(runner, source, generated) if generated else source), bool(orders)


def _wire(runner, source: str, generated: dict[str, str]) -> str:
    prefix = Path(runner.runtime_config_path).stem
    pending = {}
    for name, body in generated.items():
        dest = Path(runner.user_lua_path) / f"{prefix}.{name}"
        original = f"--lua-init=@lua/{name}"
        if [line.strip() for line in source.splitlines()].count(original) != 1:
            raise ValueError(f"missing or ambiguous {name} init")
        source = _replace(source, original, f"--lua-init=@{runner._learned_lua_config_arg(str(dest))}")
        pending[dest] = body
    for dest, body in pending.items():
        _write(dest, body)
    return source
