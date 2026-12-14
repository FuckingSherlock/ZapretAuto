import re
from collections.abc import Iterator


_STRATEGY_TAG_RE = re.compile(r":strategy=\d+")
_STRATEGY_NUM_RE = re.compile(r":strategy=(\d+)")
_CIRCULAR_RE = re.compile(r"^--lua-desync=(?:circular|circular_quality)(?::|$)", re.IGNORECASE)
_UNKNOWN_UDP_RE = re.compile(r"^--lua-desync=circular_quality(?::[^:\s]+)*:key=unknown(?=:|$)", re.IGNORECASE)


def _unknown_udp_plans(lines: list[str]) -> Iterator[list[tuple[int, int]]]:
    """Yield (line index, ID) once per strategy row, not once per action.

    The unknown UDP controller consumes the entire plan up to --new.
    Inner circular/payload markers don't isolate their actions from it.
    """
    rows: list[tuple[int, int]] | None = None
    for index, raw in enumerate(lines):
        line = raw.strip()
        if line == "--new" or line.startswith("--new="):
            if rows:
                yield rows
            rows = None
        elif rows is None and _UNKNOWN_UDP_RE.match(line):
            rows = []
        elif rows is not None and line.startswith("--lua-desync="):
            if tag := _STRATEGY_NUM_RE.search(line):
                rows.append((index, int(tag[1])))
    if rows:
        yield rows


def strip_strategy_tags(content: str) -> str:
    """Removes all ':strategy=N' tags from text."""
    if not content:
        return ""
    return _STRATEGY_TAG_RE.sub("", content)


def renumber_circular_strategies(content: str) -> str:
    """Assigns :strategy=N to strategy lines after circular/circular_quality.

    Numbering rules:
    - Counter resets at each `--new` block.
    - Counter resets when a new `--payload=...` group starts.
    - `--lua-desync=circular...` / `--lua-desync=circular_quality...` lines are not numbered.
    - Multiple `--lua-desync=...` on the same line get the same strategy number.
    - Repeated row IDs in the unknown UDP plan are separated after numbering.
    """
    lines = (content or "").splitlines()
    result: list[str] = []

    after_circular = False
    strategy_counter = 0
    current_payload: object = object()

    for raw in lines:
        stripped = (raw or "").strip()

        if stripped == "--new" or stripped.startswith("--new="):
            after_circular = False
            strategy_counter = 0
            current_payload = object()
            result.append(raw)
            continue

        cleaned = _STRATEGY_TAG_RE.sub("", stripped)

        if _CIRCULAR_RE.match(cleaned):
            after_circular = True
            strategy_counter = 0
            current_payload = object()
            result.append(cleaned)
            continue

        if after_circular and cleaned.startswith("--payload="):
            payload = cleaned[len("--payload="):]
            if payload != current_payload:
                current_payload = payload
                strategy_counter = 0
            result.append(cleaned)
            continue

        if after_circular and cleaned.startswith("--lua-desync="):
            strategy_counter += 1
            parts = re.split(r"(?<=\S)\s+(?=--)", cleaned)
            tagged_parts: list[str] = []
            for part in parts:
                part_clean = _STRATEGY_TAG_RE.sub("", part)
                if part_clean.startswith("--lua-desync="):
                    part_clean = f"{part_clean}:strategy={strategy_counter}"
                tagged_parts.append(part_clean)
            result.append(" ".join(tagged_parts))
            continue

        result.append(_STRATEGY_TAG_RE.sub("", raw))

    # Keep every first occurrence (including pass #1) and every unambiguous
    # historical ID in place. Only later colliding rows need fresh IDs.
    for rows in _unknown_udp_plans(result):
        last = max(number for _, number in rows)
        seen: set[int] = set()
        for index, number in rows:
            if number in seen:
                last += 1
                result[index] = _STRATEGY_NUM_RE.sub(f":strategy={last}", result[index])
            else:
                seen.add(number)

    return "\n".join(result)


def apply_strategy_permutation(content: str, perm: dict[int, int] | None) -> str:
    """Переписывает теги ``:strategy=N`` согласно ``perm`` ({старый номер: новый}).

    Строки конфига не перемещаются (payload-группировка и блоки ``--new``
    не трогаются) — меняется только числовой порядок перебора стратегий
    движком (``circular`` ротирует ``nstrategy`` по номерам). Номера вне
    ``perm`` сохраняются как есть.
    """
    if not content or not perm:
        return content

    def _repl(match: "re.Match[str]") -> str:
        old_no = int(match.group(1))
        return f":strategy={perm.get(old_no, old_no)}"

    # The legacy permutation comes from TLS. Never let it displace UDP pass
    # or merge distinct IDs in a shorter plan by applying only half a swap.
    lines = content.splitlines(keepends=True)
    protected: set[int] = set()
    for rows in _unknown_udp_plans(lines):
        ids = {number for _, number in rows}
        if perm.get(1, 1) != 1 or {perm.get(n, n) for n in ids} != ids:
            protected.update(index for index, _ in rows)
    return "".join(
        line if i in protected else _STRATEGY_NUM_RE.sub(_repl, line)
        for i, line in enumerate(lines)
    )
