"""orch.core.strategy_numbering.apply_strategy_permutation (задача 3b).

perm {старый: новый} переписывает только теги :strategy=N — строки не двигаются.
"""

from __future__ import annotations

import hashlib
import re

from orch.core.learning_order import layouts, runtime_orders
from orch.core.runtime_config import build_orchestra_runtime_config
from orch.core.strategy_numbering import apply_strategy_permutation, renumber_circular_strategies


TEXT = (
    "--lua-desync=circular\n"
    "--lua-desync=s1:strategy=1\n"
    "--lua-desync=s2:strategy=2 --lua-desync=s3:strategy=2\n"
    "--payload=m1\n"
    "--lua-desync=s4:strategy=3\n"
)


# The controller sees a single execution plan, even across legacy circular markers.
UDP_PLAN = """\
--filter-l7=unknown
--filter-udp=443
--lua-desync=circular_quality:hostkey=udp_global_hostkey:key=unknown
--payload=all
--lua-desync=pass:strategy=1
--lua-desync=a --lua-desync=b
--lua-desync=circular
--lua-desync=fake:strategy=1
--lua-desync=c --lua-desync=d
--lua-desync=e
--lua-desync=circular
--lua-desync=fake
--lua-desync=f
--lua-desync=g
--lua-desync=h
"""


def test_unknown_udp_pass_is_the_only_action_for_one():
    text = build_orchestra_runtime_config(UDP_PLAN)
    # Match the controller's selection: every action with the selected ID runs.
    actions = re.findall(r"--lua-desync=(\w+):strategy=1\b", text)
    assert actions == ["pass"]
    assert text.count("--lua-desync=fake:strategy=") == 2
    assert renumber_circular_strategies(text) == text.rstrip("\n")


def test_unknown_udp_keeps_first_ids_and_compound_lines():
    text = renumber_circular_strategies(UDP_PLAN)
    ids = [re.findall(r":strategy=(\d+)", line) for line in text.splitlines() if ":strategy=" in line]
    assert all(len(set(row)) == 1 for row in ids)
    assert sorted(int(row[0]) for row in ids) == list(range(1, 10))
    assert "--lua-desync=a:strategy=2 --lua-desync=b:strategy=2" in text
    assert "--lua-desync=e:strategy=3" in text
    assert "--lua-desync=h:strategy=4" in text
    assert [len(row) for row in ids] == [1, 2, 1, 2, 1, 1, 1, 1, 1]


def test_unknown_udp_old_combined_score_does_not_transfer_to_first_row():
    layout = layouts(UDP_PLAN)
    assert set(layout["unknown"]) == set(range(2, 10))  # #1 reserved for pass
    old_pair = b"--lua-desync=a --lua-desync=b\n--lua-desync=c --lua-desync=d\n--lua-desync=f"
    saved = {"version": 1, "orders": {"unknown": [
        [2, hashlib.sha256(old_pair).hexdigest()],
        [4, hashlib.sha256(b"--lua-desync=h").hexdigest()],
    ]}}
    # #4 is unchanged and keeps its position; #2 used to mean several rows.
    assert runtime_orders(layout, saved)["unknown"] == [1, 4, 2, 3, 5, 6, 7, 8, 9]


def test_unknown_udp_uses_profile_not_payload_or_nested_circular_as_boundary():
    source = UDP_PLAN.replace("--lua-desync=circular\n", "--payload=other\n", 1)
    other = "--lua-desync=circular_quality:key=quic\n--lua-desync=first"
    text = renumber_circular_strategies(source + "--new=2\n" + other + "\n--new\n" + UDP_PLAN)
    before, after = text.split("--new=2\n")
    assert before.count(":strategy=1\n") == 1
    assert after.startswith(other + ":strategy=1\n--new\n")
    assert after.endswith(renumber_circular_strategies(UDP_PLAN))


def test_tls_permutation_cannot_move_or_alias_unknown_udp_pass():
    source = "--lua-desync=circular_quality:key=tls\n--lua-desync=x\n--lua-desync=y\n--new\n" + UDP_PLAN
    for perm in ({1: 2, 2: 1}, {2: 1}):
        tls, udp = build_orchestra_runtime_config(source, strategy_perm=perm).split("--new\n")
        assert "--lua-desync=y:strategy=1" in tls
        assert re.findall(r"--lua-desync=(\w+):strategy=1\b", udp) == ["pass"]


class TestApplyStrategyPermutation:
    def test_full_perm_is_bijection_on_tags(self):
        perm = {1: 3, 2: 1, 3: 2}
        result = apply_strategy_permutation(TEXT, perm)
        assert "--lua-desync=s1:strategy=3" in result
        assert "--lua-desync=s2:strategy=1 --lua-desync=s3:strategy=1" in result
        assert "--lua-desync=s4:strategy=2" in result
        # все теги в результате — биекция 1..3
        tags = sorted(int(m) for m in re.findall(r":strategy=(\d+)", result))
        assert tags == [1, 1, 2, 3]  # два тега s2/s3 имели номер 2 -> оба стали 1

    def test_partial_perm_preserves_numbers_outside_perm(self):
        result = apply_strategy_permutation(TEXT, {2: 9})
        assert ":strategy=1" in result  # s1 не тронут
        assert "--lua-desync=s2:strategy=9" in result
        assert ":strategy=3" in result  # s4 не тронут

    def test_empty_perm_returns_identical(self):
        assert apply_strategy_permutation(TEXT, {}) == TEXT
        assert apply_strategy_permutation(TEXT, None) == TEXT  # type: ignore[arg-type]

    def test_empty_content(self):
        assert apply_strategy_permutation("", {1: 2}) == ""
        assert apply_strategy_permutation("", None) == ""

    def test_lines_not_moved(self):
        result = apply_strategy_permutation(TEXT, {1: 2, 2: 1, 3: 3})
        lines = result.splitlines()
        original_lines = TEXT.splitlines()
        # порядок строк сохранён, меняются только числа в тегах
        assert [line.split(":")[0] for line in lines] == [line.split(":")[0] for line in original_lines]
