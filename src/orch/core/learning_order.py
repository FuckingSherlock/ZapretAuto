"""Stable, content-checked trial order; never renumber the strategy IDs used by locks."""
from __future__ import annotations

import hashlib
import json
from collections import Counter
import re
from fractions import Fraction
from pathlib import Path
from statistics import median

from orch.core.strategy_numbering import renumber_circular_strategies, strip_strategy_tags
from orch.infra import storage

SECTION_ORDER = "learning_order"
_RELIABILITY_GAP = Fraction(5, 100)
_MIN_RTT_SAMPLES = 3
Layout = dict[str, dict[int, str]]
_KEY = re.compile(r":key=([a-z0-9_]+)(?=:|$)")
_NUMBER = re.compile(r":strategy=(\d+)(?:\s|$)")


def layouts(source: str) -> Layout:
    """A quality controller consumes ALL tagged actions until --new.

    Nested legacy circular markers reset numbering, not the execution plan.
    An ID is therefore the ordered concatenation of all its actions. A second
    independent profile with the same key is ambiguous: do not rank either.
    """
    profiles: dict[str, dict[int, list[str]]] = {}
    seen = set()
    key = None
    for raw in renumber_circular_strategies(source.lstrip("\ufeff")).splitlines():
        line = raw.strip()
        if line == "--new" or line.startswith("--new="):
            key = None
        elif line.startswith("--lua-desync=circular_quality:"):
            match = _KEY.search(line)
            key = match[1] if match else None
            if key not in storage.ORCHESTRA_ASKEYS:
                key = None
            elif key in seen:
                profiles.pop(key, None)
                key = None
            else:
                profiles[key] = {}
                seen.add(key)
        elif key and line.startswith("--lua-desync=") and (match := _NUMBER.search(line)):
            normalized = " ".join(strip_strategy_tags(line).split())
            profiles[key].setdefault(int(match[1]), []).append(normalized)
    result = {}
    for key, actions in profiles.items():
        if not actions or set(actions) != set(range(1, len(actions) + 1)):
            continue
        # Direct/skip-pass has a fixed slot when supplied. QUIC #1, for
        # example, is a real strategy and must participate in the ranking.
        if actions[1][0] == "--lua-desync=pass":
            actions.pop(1)
        if actions:
            result[key] = {
                n: hashlib.sha256("\n".join(rows).encode()).hexdigest()
                for n, rows in actions.items()
            }
    return result


def layout_for_runner(runner) -> Layout:
    from orch.core.strategy_catalog import append_enabled_to_source

    source = Path(runner.config_path).read_text(encoding="utf-8-sig")
    catalog = storage.get_strategy_catalog()
    if catalog:
        source, _, _ = append_enabled_to_source(source, catalog)
    return layouts(source)


def _orders(saved) -> dict:
    if isinstance(saved, dict) and saved.get("version") == 1 and isinstance(saved.get("orders"), dict):
        return saved["orders"]
    return {}


def _valid(rows, ids: dict[int, str]) -> list[int]:
    """Keep only same-ID, same-body entries; never reuse stale numeric IDs."""
    result = {}
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, list) and len(row) == 2:
                n, digest = row
                if type(n) is int and n in ids and ids[n] == digest:
                    result[n] = None
    return list(result)


def seed_order(layout: Layout) -> dict:
    """Only anonymous content hashes, no user history, names or raw scores."""
    try:
        seed = json.loads(Path(__file__).with_name("learning_order_seed.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(seed, dict) or seed.get("version") != 1 or not isinstance(seed.get("ranks"), dict):
        return {}
    orders = {}
    for key, ids in layout.items():
        rank = seed["ranks"].get(key)
        if not isinstance(rank, dict):
            continue
        occurrences = Counter(ids.values())
        match = [[n, h] for n, h in ids.items()
                 if occurrences[h] == 1 and type(rank.get(h)) is int and rank[h] > 0]
        if match:
            orders[key] = sorted(match, key=lambda row: rank[row[1]])
    return {"version": 1, "orders": orders} if orders else {}


def _prefer_low_rtt(sequence: list[int], scores: dict, ids: dict, evidence: dict) -> None:
    """Reorder only within 5 percentage points of each cohort's original leader.

    Compare medians on shared destinations only. Each matching bucket has one
    normalized vote, so a busy or distant server cannot dominate the result.
    Pairwise preferences need not be transitive: use bounded stable insertion,
    not a sort comparator. Never swap with a missing or incomparable slot.
    """
    medians = {
        n: {key: median(samples) for key, samples in evidence.get(ids[n], {}).items()
            if len(samples) >= _MIN_RTT_SAMPLES}
        for n in sequence if scores.get(n, 0) > 0
    }
    start = 0
    leader = None
    for i, n in enumerate(sequence):
        if n not in medians:
            break  # Zero-success and untested tails never move.
        if leader is None or leader - scores[n] > _RELIABILITY_GAP:
            start, leader = i, scores[n]
        left = medians[n]
        if not left:
            continue
        pos = i
        for j in range(i - 1, start - 1, -1):
            right = medians[sequence[j]]
            shared = left.keys() & right.keys()
            if not shared:
                continue
            if median((left[k] - right[k]) / (left[k] + right[k]) for k in shared) >= 0:
                break
            sequence[j], sequence[pos] = n, sequence[j]
            pos = j


def rank_order(layout: Layout, counts: dict, previous=None, rtt=None) -> dict:
    """Measured fractions first, optionally refine near-equal positive rates by RTT."""
    orders = dict(_orders(previous))
    defaults = _orders(seed_order(layout))
    buckets = storage.learning_rtt_buckets(rtt)
    for key, ids in layout.items():
        scores = {}
        for n, pair in counts.get(key, {}).items():
            if type(n) is not int or n not in ids or not isinstance(pair, (list, tuple)) or len(pair) != 2:
                continue
            ok, fail = pair
            if type(ok) is int and type(fail) is int and min(ok, fail) >= 0 and ok + fail:
                scores[n] = Fraction(ok, ok + fail)
        if scores:
            before = _valid(orders.get(key, defaults.get(key)), ids)
            sequence = list(dict.fromkeys([*before, *sorted(ids)]))
            sequence.sort(key=lambda n: scores.get(n, -1), reverse=True)
            if key in buckets:
                _prefer_low_rtt(sequence, scores, ids, buckets[key])
            orders[key] = [[n, ids[n]] for n in sequence]
    return {"version": 1, "orders": orders} if orders else {}


def runtime_orders(layout: Layout, saved) -> dict[str, list[int]]:
    """Full permutations for Lua. New or modified entries follow known ones."""
    result = {}
    for key, rows in {**_orders(seed_order(layout)), **_orders(saved)}.items():
        ids = layout.get(key)
        if ids and (known := _valid(rows, ids)):
            reserved = [1] if 1 not in ids else []
            result[key] = list(dict.fromkeys(reserved + known + sorted(ids)))
    return result
