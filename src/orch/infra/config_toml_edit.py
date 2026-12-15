"""Хирургическая правка переключателей в config.toml: комментарии и CRLF сохраняются.

Зачем отдельный модуль, а не ``tomli_w`` (как в
``OrchestraService._update_config_toml_section``): config.toml — файл
пользователя, насыпанный комментариями-инструкциями, а пересборка файла из
разобранного dict'а их теряет целиком. Здесь правка идёт построчно: меняется
ровно значение enabled в [pass_first], [engines] или [[engines.instances]], остальные байты файла остаются как были.

Инварианты:

- результат обязан разбираться ``tomllib`` и содержать ожидаемые значения —
  иначе файл не трогаем вообще (``ConfigEditError``), config.toml не портится;
- запись атомарная: временный файл рядом + ``os.replace``; кодировка (UTF-8,
  с BOM или без), переводы строк (CRLF/LF) и trailing-newline исходника
  сохраняются;
- секция ``[engines]`` и ``[[engines.instances]]`` не появляются «на всякий
  случай»: они создаются только при явном персисте, т.е. когда фича в рантайме
  уже включена (иначе до персиста дело не доходит — сервис отвечает 400).

Модуль чистый: никаких импортов orch.* (кроме stdlib), поэтому его удобно
проверять на текстах, без файловой системы и без сервиса.
"""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

# Метка, которой помечаются автоматически дописанные экземпляры: человек,
# открывший config.toml, должен понимать, откуда взялся блок.
AUTOWRITTEN_COMMENT = "# Записано из API (POST /api/engines/{name}/enable): тумблеры экземпляров."

_ENGINES_TABLE = "engines"
_INSTANCES_TABLE = "engines.instances"

# Заголовок таблицы: ``[engines]`` / ``[[engines.instances]]`` (+ хвостовой комментарий).
_HEADER_RE = re.compile(r"^\s*(?P<open>\[\[?)(?P<path>[^\[\]]+)(?P<close>\]\]?)")
# Строка ключа: ``  enabled = true   # комментарий``.
_KEY_RE = re.compile(
    r"^(?P<lead>\s*)(?P<key>[A-Za-z0-9_.\-]+)(?P<assign>\s*=\s*)(?P<rest>.*)$"
)

_BOM = "\ufeff"
_BOM_BYTES = b"\xef\xbb\xbf"


class ConfigEditError(Exception):
    """Правка config.toml не удалась; файл при этом остался нетронутым."""


# ── текст/строки ─────────────────────────────────────────────────────────────


def _split_lines(text: str) -> list[str]:
    """Делит текст только по ``\\n`` (в отличие от ``str.splitlines``).

    ``str.splitlines`` режет ещё и по ``\\x0b``/``\\x1c``/``\\u2028``: для файла
    конфигурации это была бы молчаливая потеря куска строки при обратной
    склейке. Здесь границей считается ровно LF, CR остаётся внутри строки.
    """
    lines: list[str] = []
    start = 0
    index = text.find("\n")
    while index != -1:
        lines.append(text[start : index + 1])
        start = index + 1
        index = text.find("\n", start)
    if start < len(text):
        lines.append(text[start:])
    return lines


def _newline_of(text: str) -> str:
    """Доминирующий перевод строки файла: CRLF, если его не меньше, чем LF."""
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    return "\r\n" if crlf > lf else "\n"


def _line_body(line: str) -> tuple[str, str]:
    """Строка без конца → (тело без CR/LF, хвост CR/LF)."""
    body = line.rstrip("\r\n")
    return body, line[len(body) :]


def _header_path(line: str) -> str | None:
    """Путь таблицы из строки-заголовка (``[engines]`` → ``engines``), иначе None."""
    body, _ending = _line_body(line)
    match = _HEADER_RE.match(body)
    if not match:
        return None
    opened, closed = match.group("open"), match.group("close")
    if len(opened) != len(closed):  # «[[x]» — битый заголовок, не наш случай
        return None
    return ".".join(part.strip() for part in match.group("path").split("."))


def _table_blocks(lines: Sequence[str]) -> list[tuple[int, int, str]]:
    """Все блоки таблиц файла: [(начало, конец_эксклюзивно, путь)]."""
    heads = [
        (index, path)
        for index, line in enumerate(lines)
        if (path := _header_path(line)) is not None
    ]
    blocks: list[tuple[int, int, str]] = []
    for position, (index, path) in enumerate(heads):
        end = heads[position + 1][0] if position + 1 < len(heads) else len(lines)
        blocks.append((index, end, path))
    return blocks


def _split_value_comment(rest: str) -> tuple[str, str]:
    """``true  # тумблер`` → (``true ``, ``# тумблер``); кавычки уважаются."""
    quote = ""
    escaped = False
    for index, char in enumerate(rest):
        if escaped:
            escaped = False
            continue
        if quote:
            if char == "\\" and quote == '"':
                escaped = True
            elif char == quote:
                quote = ""
            continue
        if char in ("'", '"'):
            quote = char
        elif char == "#":
            return rest[:index], rest[index:]
    return rest, ""


def _bool_text(value: bool) -> str:
    return "true" if bool(value) else "false"


def _string_text(value: Any) -> str:
    """Строка → TOML basic string (экранируются только \\ и ")."""
    text = str(value or "")
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _string_list_text(values: Iterable[Any]) -> str:
    items = [_string_text(item) for item in values or () if str(item).strip()]
    return "[" + ", ".join(items) + "]"


# ── правка строк ─────────────────────────────────────────────────────────────


def _set_key_in_range(
    lines: list[str], start: int, end: int, key: str, value_text: str
) -> bool:
    """Ставит ``key = value_text`` в строках [start, end); False — ключа нет.

    Сохраняются отступ, выравнивание вокруг ``=``, хвостовой комментарий и
    конец строки исходника.
    """
    for index in range(start, end):
        body, ending = _line_body(lines[index])
        match = _KEY_RE.match(body)
        if not match or match.group("key") != key:
            continue
        value_part, comment = _split_value_comment(match.group("rest"))
        # Пробелы перед комментарием сохраняем как были (иначе выравнивание
        # «enabled = true    # тумблер» съезжало бы к одному пробелу).
        gap = value_part[len(value_part.rstrip()) :] or " "
        tail = (gap + comment) if comment else ""
        lines[index] = (
            f"{match.group('lead')}{match.group('key')}{match.group('assign')}"
            f"{value_text}{tail}{ending}"
        )
        return True
    return False


def _insert_at_block_end(lines: list[str], end: int, text_lines: list[str]) -> list[str]:
    """Вставляет строки в конец блока (перед следующим заголовком или в EOF)."""
    head = lines[:end]
    tail = lines[end:]
    newline = _newline_of("".join(lines))
    if head and not head[-1].endswith("\n"):
        head[-1] = head[-1] + newline
    if head:
        body, _ending = _line_body(head[-1])
        if body.strip():
            head.append(newline)
    return head + text_lines + tail


def _instance_name_in_block(lines: Sequence[str], start: int, end: int) -> str:
    """Имя экземпляра из ``name = "..."`` внутри блока ``[[engines.instances]]``."""
    for index in range(start + 1, end):
        body, _ending = _line_body(lines[index])
        match = _KEY_RE.match(body)
        if not match or match.group("key") != "name":
            continue
        value, _comment = _split_value_comment(match.group("rest"))
        return value.strip().strip("'\"")
    return ""


def _instance_block_text(
    name: str, enabled: bool, spec: Mapping[str, Any] | None, newline: str
) -> list[str]:
    """Текст одного ``[[engines.instances]]`` из спеки рантайма."""
    spec = spec or {}
    rows = [
        f"[[{_INSTANCES_TABLE}]]",
        f"name = {_string_text(name)}",
        f"enabled = {_bool_text(enabled)}",
        f"tcp_ports = {_string_list_text(spec.get('tcp_ports') or ())}",
        f"udp_ports = {_string_list_text(spec.get('udp_ports') or ())}",
        f"capture_inbound = {_bool_text(bool(spec.get('capture_inbound', True)))}",
        f"raw_parts = {_string_list_text(spec.get('raw_parts') or ())}",
        f"learning_enabled = {_bool_text(bool(spec.get('learning_enabled', True)))}",
    ]
    return [row + newline for row in rows]


# ── публичные правки текста ──────────────────────────────────────────────────


def set_engines_enabled(text: str, enabled: bool) -> str:
    """Ставит ``[engines].enabled``; секция/ключ создаются, если их нет."""
    return _set_table_enabled(text, _ENGINES_TABLE, enabled)


def _set_table_enabled(text: str, table: str, enabled: bool) -> str:
    newline = _newline_of(text)
    lines = _split_lines(text)
    blocks = _table_blocks(lines)
    block = next(
        ((start, end) for start, end, path in blocks if path == table), None
    )
    if block is None:
        if not lines:
            lines = [f"[{table}]{newline}"]
        else:
            if not lines[-1].endswith("\n"):
                lines[-1] += newline
            if _line_body(lines[-1])[0].strip():
                lines.append(newline)
            lines.append(f"[{table}]{newline}")
        lines.append(f"enabled = {_bool_text(enabled)}{newline}")
        return "".join(lines)
    start, end = block
    if _set_key_in_range(lines, start + 1, end, "enabled", _bool_text(enabled)):
        return "".join(lines)
    return "".join(
        _insert_at_block_end(lines, end, [f"enabled = {_bool_text(enabled)}{newline}"])
    )


def set_instance_enabled(
    text: str,
    name: str,
    enabled: bool,
    instances: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Ставит ``enabled`` у экземпляра ``name`` в ``[[engines.instances]]``.

    ``instances`` — рантайм-спеки экземпляров (``name``/``tcp_ports``/...):
    если в файле нет блока для какого-то из них (секции нет вовсе или она
    короче рантайма), блок дописывается целиком — иначе после перезапуска
    экземпляр взял бы дефолты и потерял свои наборы портов.
    """
    newline = _newline_of(text)
    lines = _split_lines(text)
    blocks = _table_blocks(lines)
    instance_blocks = [
        (start, end) for start, end, path in blocks if path == _INSTANCES_TABLE
    ]
    names_in_file = {
        _instance_name_in_block(lines, start, end): (start, end)
        for start, end in instance_blocks
    }
    names_in_file.pop("", None)

    keys = {str(spec.get("name") or ""): spec for spec in instances or () if str(spec.get("name") or "")}
    keys.setdefault(name, {})

    target = names_in_file.get(name)
    if target is not None:
        start, end = target
        if not _set_key_in_range(lines, start + 1, end, "enabled", _bool_text(enabled)):
            insert_at = start + 1
            for index in range(start + 1, end):
                body, _ending = _line_body(lines[index])
                match = _KEY_RE.match(body)
                if match and match.group("key") == "name":
                    insert_at = index + 1
                    break
            lines.insert(insert_at, f"enabled = {_bool_text(enabled)}{newline}")
        return "".join(lines)

    # Блока нет: дописываем недостающие экземпляры в конец секции [engines].
    missing = [key for key in keys if key and key not in names_in_file]
    if not missing:
        return "".join(lines)
    engines_block = next(
        ((start, end) for start, end, path in blocks if path == _ENGINES_TABLE), None
    )
    blocks_text: list[str] = [AUTOWRITTEN_COMMENT.format(name=name) + newline]
    for key in missing:
        flag = bool(enabled) if key == name else bool(keys[key].get("enabled", True))
        blocks_text.append(newline)
        blocks_text.extend(_instance_block_text(key, flag, keys[key], newline))
    if engines_block is None:
        # Секции [engines] нет — создаём с включённой фичей: персист возможен
        # только при включённой в рантайме фиче, поэтому enabled = true здесь
        # отражает факт, а не догадку.
        with_section = set_engines_enabled(text, True)
        inner_lines = _split_lines(with_section)
        inner_blocks = _table_blocks(inner_lines)
        _start, end = next(
            (s, e) for s, e, path in inner_blocks if path == _ENGINES_TABLE
        )
        return "".join(_insert_at_block_end(inner_lines, end, blocks_text))
    _start, end = engines_block
    return "".join(_insert_at_block_end(lines, end, blocks_text))


def validate_engines_text(
    text: str,
    *,
    instance_enabled: Mapping[str, bool] | None = None,
    engines_enabled: bool | None = None,
) -> None:
    """Проверяет, что текст разбирается и содержит ожидаемые значения.

    Вызывается до записи: config.toml пользователя не должен пострадать от
    нашей правки, поэтому «не разобралось / значение не то» = отказ, а не
    запись наполовину.
    """
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigEditError(f"config.toml после правки не разбирается: {exc}") from None
    engines = data.get(_ENGINES_TABLE)
    if not isinstance(engines, dict):
        if engines_enabled is None and not instance_enabled:
            return
        raise ConfigEditError("config.toml после правки без секции [engines]")
    if engines_enabled is not None and bool(engines.get("enabled")) != bool(engines_enabled):
        raise ConfigEditError("[engines].enabled после правки не совпал с ожидаемым")
    raw_instances = engines.get("instances")
    parsed: dict[str, bool] = {}
    if isinstance(raw_instances, list):
        for item in raw_instances:
            if isinstance(item, dict) and item.get("name"):
                parsed[str(item["name"])] = bool(item.get("enabled", True))
    for name, expected in (instance_enabled or {}).items():
        if name not in parsed:
            raise ConfigEditError(f"экземпляр «{name}» после правки отсутствует в config.toml")
        if parsed[name] != bool(expected):
            raise ConfigEditError(f"экземпляр «{name}»: enabled после правки не совпал")


# ── файл ─────────────────────────────────────────────────────────────────────


def read_config_text(path: Path) -> tuple[str, bool]:
    """Читает config.toml как UTF-8 → (текст, был ли BOM)."""
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise ConfigEditError(f"config.toml не читается: {exc}") from None
    has_bom = raw.startswith(_BOM_BYTES)
    payload = raw[len(_BOM_BYTES) :] if has_bom else raw
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigEditError(f"config.toml не в UTF-8: {exc}") from None
    return (text[1:] if text.startswith(_BOM) else text), has_bom


def write_config_text(path: Path, text: str, *, has_bom: bool = False) -> None:
    """Атомарная запись config.toml: temp рядом + os.replace."""
    target = Path(path)
    payload = (text.encode("utf-8"))
    if has_bom:
        payload = _BOM_BYTES + payload
    tmp = target.with_name(target.name + ".tmp")
    try:
        with open(tmp, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except OSError as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise ConfigEditError(f"config.toml не записан: {exc}") from None


def _parse_pass_first(text: str) -> dict[str, Any]:
    try:
        values = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigEditError(f"Некорректный config.toml: {exc}") from None
    section = values.get("pass_first", {})
    if not isinstance(section, dict) or type(section.get("enabled", False)) is not bool:
        raise ConfigEditError("Ожидается логическое значение [pass_first].enabled")
    return values


def read_pass_first_enabled(path: Path) -> bool:
    """Не выдавать отсутствие доступа или ошибку TOML за выключенный режим."""
    text, _ = read_config_text(path)
    return _parse_pass_first(text).get("pass_first", {}).get("enabled", False)


def persist_pass_first_enabled(path: Path, enabled: bool) -> None:
    """Разрешаем только изменение флага, не других значений TOML."""
    if type(enabled) is not bool:
        raise ConfigEditError("Ожидается логическое значение [pass_first].enabled")
    text, has_bom = read_config_text(path)
    expected = _parse_pass_first(text)
    section = expected.setdefault("pass_first", {})
    if section.get("enabled") is enabled:
        return
    section["enabled"] = enabled
    updated = _set_table_enabled(text, "pass_first", enabled)
    if not text.endswith("\n"):
        updated = updated.rstrip("\r\n")
    if _parse_pass_first(updated) != expected:
        raise ConfigEditError("Не удалось изменить только [pass_first].enabled")
    write_config_text(path, updated, has_bom=has_bom)


def persist_instance_enabled(
    path: Path,
    name: str,
    enabled: bool,
    instances: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Персист тумблера одного экземпляра: читает, правит, проверяет, пишет.

    Возвращает новый текст файла (для тестов/диагностики). Любая проблема —
    ``ConfigEditError``, файл остаётся как был.

    Валидируется ровно целевой экземпляр: существующие блоки остальных
    экземпляров правка не трогает, поэтому их ``enabled`` файлу не навязывается.
    У primary («general») поле ``enabled`` игнорируется вовсе (docs/
    engine-instances.md «Постоянное деление»): легаси-значение в файле
    (например, ``false`` от старой версии, где у «общего» ещё был тумблер)
    не должно ронять персист чужого тумблера. Недостающие блоки дописываются
    целиком из ``instances`` — их значения корректны по построению.
    """
    text, has_bom = read_config_text(path)
    updated = set_instance_enabled(text, name, enabled, instances)
    validate_engines_text(updated, instance_enabled={name: bool(enabled)}, engines_enabled=True)
    write_config_text(path, updated, has_bom=has_bom)
    return updated


__all__ = [
    "AUTOWRITTEN_COMMENT",
    "ConfigEditError",
    "persist_instance_enabled",
    "persist_pass_first_enabled",
    "read_pass_first_enabled",
    "read_config_text",
    "set_engines_enabled",
    "set_instance_enabled",
    "validate_engines_text",
    "write_config_text",
]
