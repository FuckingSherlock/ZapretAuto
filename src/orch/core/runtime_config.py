"""Сборка рабочей копии конфига оркестратора (circular-config.runtime.txt).

Файл поставки ``lua/circular-config.txt`` только читается: он входит в
манифест целостности установки, и любая запись в него выглядит как порча.
Всё, что оркестратору нужно поверх поставки, попадает только в рабочую копию.

Почему дополнительные опции пишутся внутрь копии, а не в командную строку:
winws2, запущенный как ``winws2 @file``, читает опции только из файла и
молча игнорирует всё остальное в argv (zapret2 nfqws.c, manual.md
``@<config_file>``). Поэтому предзагрузка выученных стратегий
(``--lua-init``) и вывод отладки в stdout (``--debug=1``) должны стоять в
самом файле.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from orch.core.strategy_numbering import apply_strategy_permutation, renumber_circular_strategies


# Разбор строк LOCK/SUCCESS/FAIL в OrchestraRunner._read_output читает
# отладочный вывод winws2 из stdout — без --debug=1 этих строк нет.
ORCHESTRA_DEBUG_OPTION = "--debug=1"

_BOM = "﻿"


def _is_debug_option(stripped: str) -> bool:
    return stripped == "--debug" or stripped.startswith("--debug=")


def _insert_after_last_wf_line(lines: list[str], new_line: str) -> None:
    """Вставляет new_line после последней строки, начинающейся с ``--wf-`` (in-place).

    Если строк ``--wf-`` нет — в конец блока фильтров в начале файла (после
    последней подряд идущей сверху строки-опции ``--...``), иначе в начало списка.
    """
    last_wf = -1
    for index, raw in enumerate(lines):
        if raw.strip().startswith("--wf-"):
            last_wf = index
    if last_wf >= 0:
        lines.insert(last_wf + 1, new_line)
        return
    insert_at = 0
    for index, raw in enumerate(lines):
        stripped = raw.strip()
        if stripped.startswith("--"):
            insert_at = index + 1
        elif stripped or insert_at > 0:
            break
    lines.insert(insert_at, new_line)


def build_probe_exclusion_raw_filter(port_min: int, port_max: int) -> str:
    """Raw-фильтр исключения baseline-портов проб из перехвата движком.

    Позитивная форма через tcp/udp SrcPort (outbound) / DstPort (inbound):
    ``outbound and (...) or inbound and (...) or (!tcp and !udp)`` — вставляется
    как ``--wf-raw-filter=<value>`` (AND-ится ко всему фильтру, один на запуск).

    Грабли (проверено живьём на winws2 f01107c):
    - ``!(...)`` — отрицание скобочной группы — не парсится (exit 87, "windivert:
      error opening filter");
    - ``localPort<MIN or localPort>MAX`` парсится, но на NETWORK-слое НЕ матчит
      ничего: движок жив, лог пуст, пакеты не перехватываются (эмпирически:
      донорский фильтр 1635 packet-строк за 6с, вариант с localPort — 0).
    """
    lo = int(port_min)
    hi = int(port_max)
    if hi < lo:
        lo, hi = hi, lo
    return (
        "outbound and ((tcp and (tcp.SrcPort<{lo} or tcp.SrcPort>{hi})) or "
        "(udp and (udp.SrcPort<{lo} or udp.SrcPort>{hi}))) or "
        "inbound and ((tcp and (tcp.DstPort<{lo} or tcp.DstPort>{hi})) or "
        "(udp and (udp.DstPort<{lo} or udp.DstPort>{hi}))) or (!tcp and !udp)"
    ).format(lo=lo, hi=hi)


def apply_instance_filters(source_text: str, spec: Any) -> str:
    """Переписывает ``--wf-*`` строки поставки под один экземпляр движка.

    docs/engine-instances.md: каждый пакет обязан попадать ровно в один
    экземпляр, поэтому фильтры портов у экземпляров свои (дизъюнктность
    проверяет ``orch.core.engine_instances`` ДО генерации):

    - ``--wf-tcp-out`` / ``--wf-udp-out`` → наборы портов экземпляра
      (строка удаляется, если набор по протоколу пуст — протокол не
      захватывается);
    - ``--wf-tcp-in`` / ``--wf-udp-in`` → те же наборы при ``capture_inbound``,
      иначе строки удаляются (входящий поток идёт прямо в стек,
      docs/reference/game-preset-notes.md §1);
    - ``--wf-raw-part`` → остаются только разрешённые экземпляру (payload-овые
      raw-part'ы поставки: голос/QUIC — «общему», игровые — «играм»).

    Остальные строки (включая прочие ``--wf-``) не трогаются. Вызывается на
    исходном тексте поставки ДО ``build_orchestra_runtime_config``; ``spec=None``
    возвращает текст без изменений (один движок — как раньше).
    """
    if spec is None:
        return str(source_text or "")
    tcp_ports = ",".join(str(token) for token in (getattr(spec, "tcp_ports", ()) or ()))
    udp_ports = ",".join(str(token) for token in (getattr(spec, "udp_ports", ()) or ()))
    capture_inbound = bool(getattr(spec, "capture_inbound", True))
    raw_parts = {str(name) for name in (getattr(spec, "raw_parts", ()) or ())}

    out_lines: list[str] = []
    emitted_wf: set[str] = set()
    for raw in str(source_text or "").splitlines():
        stripped = raw.strip()
        if not stripped.startswith("--wf-"):
            out_lines.append(raw)
            continue
        name, _sep, value = stripped.partition("=")
        if name == "--wf-tcp-out":
            if tcp_ports:
                out_lines.append(f"--wf-tcp-out={tcp_ports}")
                emitted_wf.add(name)
            continue
        if name == "--wf-udp-out":
            if udp_ports:
                out_lines.append(f"--wf-udp-out={udp_ports}")
                emitted_wf.add(name)
            continue
        if name in ("--wf-tcp-in", "--wf-udp-in"):
            ports = tcp_ports if name == "--wf-tcp-in" else udp_ports
            if capture_inbound and ports:
                out_lines.append(f"{name}={ports}")
                emitted_wf.add(name)
            continue
        if name == "--wf-raw-part":
            # Поставка: @windivert.filter/windivert_part.<имя>.txt — берём <имя>.
            part = str(value).strip()
            base = part.rsplit("/", 1)[-1]
            if base.startswith("windivert_part."):
                base = base[len("windivert_part."):]
            base = base.removesuffix(".txt")
            if base in raw_parts:
                out_lines.append(raw)
            continue
        out_lines.append(raw)

    # Строк нужного --wf- в поставке не оказалось (необычная поставка) —
    # вставляем свои после последней --wf- строки, иначе в конец блока
    # фильтров в начале файла.
    for line in (
        f"--wf-tcp-out={tcp_ports}" if tcp_ports else None,
        f"--wf-udp-out={udp_ports}" if udp_ports else None,
        f"--wf-tcp-in={tcp_ports}" if capture_inbound and tcp_ports else None,
        f"--wf-udp-in={udp_ports}" if capture_inbound and udp_ports else None,
    ):
        if line is None or line.split("=", 1)[0] in emitted_wf:
            continue
        _insert_after_last_wf_line(out_lines, line)

    return "\n".join(out_lines) + "\n"


def build_orchestra_runtime_config(
    source_text: str,
    *,
    learned_lua_arg: str | None = None,
    extra_lua_init_args: Iterable[str] = (),
    raw_filter_and: str | None = None,
    strategy_perm: Mapping[int, int] | None = None,
    exclude_ipset_args: Iterable[str] = (),
) -> str:
    """Возвращает текст рабочего конфига оркестратора.

    - служебные теги ``:strategy=N`` расставляются заново по порядку;
    - ``strategy_perm`` ({старый номер: новый}) применяется сразу после renumber
      через ``strategy_numbering.apply_strategy_permutation`` — меняются только
      номера тегов, строки не двигаются;
    - строки-комментарии ``#`` убираются: winws2 разбирает файл через
      wordexp, а в комментариях поставки есть скобки;
    - ``--debug`` задаётся ровно один раз, первой строкой, как ``--debug=1``;
    - ``--lua-init=<learned_lua_arg>`` встаёт сразу после последнего
      ``--lua-init`` поставки: выученные стратегии вызывают функции,
      объявленные в этих Lua-файлах;
    - каждый ``extra_lua_init_args`` — ещё один ``--lua-init=@<v>`` после
      последней существующей ``--lua-init=`` строки (после learned, если он есть);
    - ``raw_filter_and`` — строка ``--wf-raw-filter=<value>`` после последней
      строки, начинающейся с ``--wf-`` (или в конец блока фильтров в начале файла);
    - каждый ``exclude_ipset_args`` — строка ``--ipset-exclude=<arg>``: один
      набор в шапке файла (профиль 0, после последней ``--wf-`` строки, как
      ``raw_filter_and``) и после каждой строки ``--new``/``--new=…`` — у опции
      scope=profile, поэтому она нужна внутри каждого профиля.

    ``learned_lua_arg`` и элементы ``extra_lua_init_args`` — уже готовые для wordexp
    значения (путь в кавычках при необходимости), без префикса ``@``.
    Элементы ``exclude_ipset_args`` — plain пути (без ``@``): ``--ipset-exclude``
    относится к list-опциям, ``@`` снимается только для lua-init/wf-raw*.

    Все новые параметры опциональны: при дефолтах текст идентичен прежнему поведению.
    """
    text = str(source_text or "")
    if text.startswith(_BOM):
        text = text[len(_BOM):]

    renumbered = renumber_circular_strategies(text)
    if strategy_perm:
        renumbered = apply_strategy_permutation(renumbered, dict(strategy_perm))

    lines: list[str] = []
    for raw in renumbered.splitlines():
        stripped = raw.strip()
        if stripped.startswith("#"):
            continue
        if _is_debug_option(stripped):
            continue
        lines.append(raw)

    if raw_filter_and:
        # Значение ОБЯЗАНО быть в двойных кавычках: парсер @-конфига winws2
        # (wordexp) режет строку по пробелам — без кавычек из выражения
        # остаётся только первый токен (проверено живьём: движок открывал
        # фильтр "and (outbound)", перехватывал только outbound → ноль
        # детекций успеха, baseline-порты проб не исключались).
        _insert_after_last_wf_line(lines, f'--wf-raw-filter="{raw_filter_and}"')

    exclude_args = [str(arg) for arg in (exclude_ipset_args or ()) if str(arg).strip()]
    if exclude_args:
        # Сначала шапка (профиль 0): после последней --wf- строки.
        for arg in exclude_args:
            _insert_after_last_wf_line(lines, f"--ipset-exclude={arg}")
        # Затем после каждой строки --new / --new=… (scope опции — profile).
        with_excludes: list[str] = []
        for raw in lines:
            with_excludes.append(raw)
            stripped = raw.strip()
            if stripped == "--new" or stripped.startswith("--new="):
                for arg in exclude_args:
                    with_excludes.append(f"--ipset-exclude={arg}")
        lines = with_excludes

    lua_args: list[str] = []
    if learned_lua_arg:
        lua_args.append(learned_lua_arg)
    for extra_arg in extra_lua_init_args or ():
        if extra_arg:
            lua_args.append(str(extra_arg))
    for arg in lua_args:
        lua_line = f"--lua-init=@{arg}"
        last_init = -1
        for index, raw in enumerate(lines):
            if raw.strip().startswith("--lua-init="):
                last_init = index
        lines.insert(last_init + 1, lua_line)

    return "\n".join([ORCHESTRA_DEBUG_OPTION, *lines]) + "\n"


__all__ = [
    "ORCHESTRA_DEBUG_OPTION",
    "apply_instance_filters",
    "build_orchestra_runtime_config",
    "build_probe_exclusion_raw_filter",
]
