# -*- coding: utf-8 -*-
"""Страница «Оркестратор» Qt-GUI: статус обучения, живой лог, главный контрол.

Перенос веб-страницы src/orch/ui/static/js/pages/orchestrator.js 1:1:

- статус-карточка: фаза движка (⏸ IDLE / 🔄 LEARNING / ✅ RUNNING / 🔓 UNLOCKED
  c легендой), пилюля статуса (● Запущен/Остановлен/Запуск…/Остановка…),
  лог-ID/PID, кнопка «Запуск/Остановка» (текст и disabled по phase
  starting/stopping из bridge.status), чип «⚡ direct-ok: N»;
- живой лог: строки из bridge.log → кольцевой буфер MAX_LINES=4000;
  группировка подряд идущих строк одного домена (замок-бейдж «🔒 лок ×N»,
  счётчики «✓N · ✗N», прото-теги, heartbeat-лок «🔁 лок: …»);
  одиночное соединение = ОБЫЧНАЯ строка (без групповой обёртки), вторая
  строка того же домена инкрементально «промоутит» её в стак-группу;
- фильтры: домен (debounce 150 мс), чипы статус/прото/лок, режим any/all
  (OR/AND), счётчик «Показано X из Y»;
- «⚡» на FAIL-строках → прямая baseline-проверка цели (svc.probes_check);
- «Сбросить обучение» → подтверждение с выбором пересчёта порядка;
- расшифровка «strategy N» в строках лога (LOCKED/APPLIED/лок-heartbeat):
  orch.core.strategy_describe по рабочей копии конфига, кэш (askey, N),
  вызов через call_service, сброс кэша на старте движка;
- В «Статусе обучения» соседствуют независимые «Игровой фильтр» и Pass First.
  Игровой экземпляр управляется отдельно, primary — только мастер-кнопкой.
  Без раздельного режима или данных о games первый переключатель недоступен.
  Pass First меняет только сохранённый выбор, без автоматического рестарта.

Контракт стыка (pages/__init__.py): create_page(bridge, call_service);
bridge — QObject с сигналами status/log/error/lock/unlock/probe_result/
probe_cycle/direct_ok (payload dict), duck typing, класс не импортируется.
ВСЕ обращения к сервису — только через call_service (op в QThreadPool-воркере,
колбэки в UI-потоке). Цвета не хардкодим — тема приходит из theme.qss;
QSS-хуки — динамические свойства (phaseState, pillState, stopMode, …).
Моноширинный шрифт лога задаём явно: QFont("Consolas").
"""

from __future__ import annotations

import re
from typing import Any, Callable, Sequence

from PySide6 import QtCore, QtWidgets

from orch.core.strategy_describe import StrategyInfo, describe_strategy_info

# ---- Лимиты из orchestrator.js -------------------------------------------------

MAX_LINES = 4000
"""Кольцевой буфер строк лога (js: MAX_LINES; при превышении — trim + rerender)."""

_EXPANDED_HOSTS_KEY = "orchestrator/expanded-hosts-v1"


def _log_group_settings() -> QtCore.QSettings:
    """Локальное состояние UI, отдельно от обучения и настроек движка."""
    from orch.infra.layout import APPLICATION_PATHS

    return QtCore.QSettings(
        str(APPLICATION_PATHS.data_root / "qt-ui.ini"), QtCore.QSettings.Format.IniFormat
    )

FILTER_DEBOUNCE_MS = 150
"""Debounce ввода домен-фильтра (js: debounce(…, 150))."""

DIRECT_OK_RELOAD_MS = 500
"""Debounce обновления чипа direct-ok (js: debounce(reloadDirectOk, 500))."""

# dom.js: PHASES — заголовки фаз карточки статуса.
PHASES: dict[str, tuple[str, str]] = {
    "idle": ("⏸", "IDLE - ожидание соединений"),
    "learning": ("🔄", "LEARNING - перебирает стратегии"),
    "running": ("✅", "RUNNING - работает на лучших стратегиях"),
    "unlocked": ("🔓", "UNLOCKED - переобучение (RST блокировка)"),
}

# js: PROTO_OTHER_RE — «прочие» протоколы для чипа «UDP/др.»
PROTO_OTHER_RE = re.compile(r"\[(UDP|QUIC|STUN|DISCORD|WIREGUARD|DNS|MTPROTO|DHT|UNKNOWN)\]")

# orchestrator.js: hostFromFailLine — хост из «✗ FAIL: host:443 strategy=…»
RE_FAIL_HOST = re.compile(r"FAIL:\s*(\S+?)(?::\d+)?(?=\s+strategy=)")

# У события может быть ключ сервиса («discord voice»), не DNS-хост для ⚡.
# Как в orchestrator.js, читаем поле до разделителя, не до первого пробела.
RE_HEARTBEAT = re.compile(r"🔁 лок: (\S.*?) = strategy (?:\d+|\?)(?: ×(\d+))?")
GROUP_PATTERNS = (
    re.compile(r"[✗✓] (?:SUCCESS|FAIL): (\S.*?)(?P<port>:\d+)? strategy="),
    re.compile(r"🔒 LOCKED: (\S.*?)(?P<port>:\d+)? = strategy"),
    re.compile(r"🔓 UNLOCKED: (\S.*?)(?P<port>:\d+)? - "),
    re.compile(r"APPLIED: (\S.*?) (?:= strategy|\d+ → \d+)"),
    re.compile(r"(?:🔄 |^\[\d{2}:\d{2}:\d{2}\] \[[A-Z]+\] )Strategy rotated to \d+ \(([^()\s][^()]*)\)$"),
    RE_HEARTBEAT,
)

# orchestrator.js: groupStats — агрегаты бейджей группы
RE_LOCK_X = re.compile(r"· лок ×(\d+)")
RE_PROTO_TAG = re.compile(r"^\[\d{2}:\d{2}:\d{2}\] \[([A-Za-z]+)\]")

# Процесс-инициатор соединения (docs/process-attribution.md §4): базовое поле
# события ``proc`` от сервиса; страховка — суффикс «· имя.exe», который §4
# дописывает к строке dpi desync. На поставочном движке (pid нет) — None.
RE_PROC_SUFFIX = re.compile(r"·\s*([^\s·]+\.exe)\b", re.IGNORECASE)

# Роли данных в дереве лога
_ROLE_KIND = QtCore.Qt.UserRole  # "group" | "line"
_ROLE_HOST = QtCore.Qt.UserRole + 1  # хост группы / FAIL-строки (для ⚡)
_ROLE_PROTOS = QtCore.Qt.UserRole + 2  # прото-теги группы (для инкрементальных бейджей)
_ROLE_RAW = QtCore.Qt.UserRole + 3  # сырой текст строки лога (расшифровка стратегии)

# ---- Категория direct (фидбек живой машины) ------------------------------------
# Direct-проверки (⚡ на FAIL-строках → probes_check) пишутся в лог как
# «[INFO] ⚡ direct-проверка host (baseline): OK/FAIL…». Отдельного kind в
# SSE-пейлоаде log пока НЕТ (backend занят — не трогаем), поэтому категорию
# определяем по тексту строки. Когда в payload.log появится kind/категория,
# классификацию надо переключить на него (эта функция — единственная точка).
RE_DIRECT_MARKERS = re.compile(r"direct-проверка|direct работает|direct не работает|⚡ direct")


def is_direct_line(line: str | None) -> bool:
    """Строка относится к категории «direct» (direct-проверка цели)."""
    return bool(line) and bool(RE_DIRECT_MARKERS.search(line))


# ---- Метка экземпляра ([engines], docs/engine-instances.md §Логи) ---------------
# Строки не-primary экземпляра сервис публикует в SSE с префиксом «[<name>] »
# (commands._on_instance_output), файлы логов — orchestra_<name>_*.log. Метку
# показываем отдельной колонкой лога и даём фильтр по экземпляру; строки primary
# префикса не имеют — это «общий» экземпляр.
RE_INSTANCE_PREFIX = re.compile(r"^\[([A-Za-z][A-Za-z0-9_-]{0,23})\]\s")

# Теги в квадратных скобках, которые экземпляром НЕ являются: уровни лога и
# протокольные теги строк движка. Нужны, когда имена экземпляров ещё неизвестны
# (страница до первого ответа /api/engines).
NON_INSTANCE_TAGS = frozenset(
    {
        "INFO",
        "WARN",
        "WARNING",
        "ERROR",
        "DEBUG",
        "CRITICAL",
        "TLS",
        "HTTP",
        "UDP",
        "QUIC",
        "STUN",
        "DISCORD",
        "WIREGUARD",
        "DNS",
        "MTPROTO",
        "UNKNOWN",
    }
)

# Подписи экземпляров в UI; остальные имена показываем как в конфиге.
INSTANCE_LABELS: dict[str, str] = {"general": "общий", "games": "игры"}

# Primary-экземпляр по умолчанию (совпадает с DEFAULT_ENGINE_INSTANCES сервиса).
DEFAULT_PRIMARY_INSTANCE = "general"

# Признаки «фича выключена» в тексте ошибки: ручки /api/engines/* отвечают 400
# при enabled = false. Это не сбой UI — тумблер просто скрыт, без ошибки в статусе.
ENGINES_DISABLED_MARKERS = (
    "engines].enabled",
    "engines.enabled",
    "экземпляры движка выключены",
    "per-instance",
)


def instance_of_line(line: str | None, names: Sequence[str] = ()) -> str | None:
    """Имя экземпляра из префикса строки лога «[<name>] …» (None — метки нет).

    ``names`` — известные имена экземпляров (из /api/engines или ключа engines в
    /api/status). Пока их нет, работает запасная проверка по NON_INSTANCE_TAGS:
    «[INFO] …» и «[TLS] …» экземпляром не считаются.
    """
    match = RE_INSTANCE_PREFIX.match(str(line or ""))
    if match is None:
        return None
    tag = match.group(1)
    if names:
        return tag if tag in names else None
    return None if tag.upper() in NON_INSTANCE_TAGS else tag


def instance_label(name: str | None, primary: str | None = None) -> str:
    """Подпись экземпляра в UI: primary → «общий», games → «игры», иначе имя."""
    text = str(name or "")
    if not text:
        return ""
    if primary and text == primary:
        return INSTANCE_LABELS.get(text, "общий")
    return INSTANCE_LABELS.get(text, text)


def is_engines_disabled_error(message: str | None) -> bool:
    """Текст ошибки означает «фича [engines] выключена» (400 от ручек)."""
    text = str(message or "").lower()
    return any(marker in text for marker in ENGINES_DISABLED_MARKERS)


def ordered_instance_names(names: Sequence[str], primary: str | None = None) -> list[str]:
    """Порядок экземпляров в UI: primary первым, остальные по алфавиту.

    Порядок из ответа сервиса не годится как источник истины: bridge.status
    идёт через Qt-сигнал, а тот сериализует вложенные dict в QVariantMap
    (ключи отсортированы). Поэтому сортируем сами — вид стабилен в обоих путях.
    """
    ordered = sorted(str(name) for name in names)
    if primary and primary in ordered:
        ordered.remove(primary)
        ordered.insert(0, primary)
    return ordered


# ---- Раскладка «лог + колонка фильтров» (фидбек живой машины) -------------------
# Лог ≈2/3 ширины, фильтры — колонкой справа. Узкое окно: фильтры уезжают под
# лог (вертикальный сплиттер). Гистерезис (порог вниз/вверх) — чтобы на границе
# раскладка не «прыгала» при ресайзе.
LOG_STACK_MIN_WIDTH = 900  # уже — фильтры под логом
LOG_SPLIT_RESTORE_WIDTH = 1000  # шире — обратно колонкой справа
# Минимумы частей в горизонтальной раскладке держим ЗАМЕТНО ниже порога
# переключения: иначе виджет не сможет ужаться до «узкой» ширины и раскладка
# никогда не переедет в вертикальную.
LOG_COLUMN_MIN_WIDTH = 360  # минимум логу в горизонтальной раскладке
FILTERS_COLUMN_MIN_WIDTH = 250  # колонка фильтров не уже
# Высоту панели фильтров НЕ занижаем никогда: её минимум = минимуму контента
# лэйаута (SetDefaultConstraint). Заниженный минимум позволял сплиттеру жать
# панель в ноль при нехватке высоты — чипы уходили в h=0 (рваные полоски).
# Вместо этого страница целиком скроллится через QScrollArea#pageScroll.

# Стили страницы (без цветов — только геометрия/насыщенность: цвета из theme.qss):
# включённый чип виден акцентной рамкой (толще, цвет темы) и жирным текстом.
CHIP_QSS = """
QPushButton#chipToggle {
    padding: 3px 9px;
}
QPushButton#chipToggle:checked {
    border-width: 2px;
    padding: 2px 8px;
    font-weight: 600;
}
QPushButton#logModeBtn {
    padding: 3px 9px;
}
QPushButton#logModeBtn:checked {
    border-width: 2px;
    padding: 2px 8px;
    font-weight: 600;
}
QPushButton#miniIconButton {
    padding: 2px;
}
"""

# ---- Расшифровка номеров стратегий (фидбек живой машины) ------------------------
# В логе видно «🔒 LOCKED: host = strategy N», но что за техника — непонятно.
# Номер достаём из строк (space-форма: LOCKED/APPLIED/heartbeat), протокольный
# тег [TLS]/[QUIC]/… даёт блок askey; расшифровку даёт
# orch.core.strategy_describe.describe_strategy_info (по рабочей копии конфига).
RE_STRATEGY_SPACE = re.compile(r"strategy (\d+)")
# Протокольные теги, по которым определяется блок (те же, что форматирует runner)
PROTO_TAGS: dict[str, str] = {
    "TLS": "tls",
    "HTTP": "http",
    "UDP": "udp",
    "QUIC": "quic",
    "DISCORD": "discord",
    "WIREGUARD": "wireguard",
    "DNS": "dns",
    "MTPROTO": "mtproto",
    "STUN": "stun",
    "UNKNOWN": "unknown",
}
RE_ANY_TAG = re.compile(r"\[([A-Z]+)\]")


def strategy_ref_from_line(line: str | None) -> tuple[str, int] | None:
    """(askey, номер) из строки лога — ссылка на стратегию движка.

    Берём только «strategy N» (LOCKED/APPLIED/лок-heartbeat) — INFO-строки
    рестартов («Запуск: … N стратегий») и SUCCESS/FAIL (там «strategy=N»)
    не трогаем. Блок askey — по протокольному тегу строки ([TLS]→tls и т.д.);
    без тега ссылку не строим (не гадаем).
    """
    if not line:
        return None
    m = RE_STRATEGY_SPACE.search(line)
    if not m:
        return None
    for tag in RE_ANY_TAG.findall(line):
        askey = PROTO_TAGS.get(tag)
        if askey:
            return askey, int(m.group(1))
    return None


# ==== Чистые функции спеки (порты из orchestrator.js / dom.js) ====================


def proc_from_payload(payload: Any) -> str | None:
    """Процесс-инициатор строки лога: поле события ``proc`` либо суффикс «· имя.exe».

    Контракт docs/process-attribution.md §4: сервис публикует ``{"line", "pid", "proc"}``
    для dpi desync-строк патченного движка; у поставочного движка pid нет, и обе
    величины None — тогда и чипа процесса не появляется. Имя нормализуем в нижний
    регистр: ключ политики процесса тоже basename в нижнем регистре.
    """
    if isinstance(payload, dict):
        value = payload.get("proc")
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
        payload = payload.get("line")
    if isinstance(payload, str):
        match = RE_PROC_SUFFIX.search(payload)
        if match:
            return match.group(1).lower()
    return None


def host_from_fail_line(line: str | None) -> str | None:
    """js: hostFromFailLine — хост FAIL-строки (для кнопки «⚡» direct-проверки)."""
    if not line or "✗" not in line:
        return None
    m = RE_FAIL_HOST.search(line)
    return m.group(1) if m else None


def host_from_line(line: str | None) -> str | None:
    """js: hostFromLine — хост строки для группировки (исходы, локи, APPLIED, лок-heartbeat)."""
    if not line:
        return None
    for pattern in GROUP_PATTERNS:
        m = pattern.search(line)
        if m:
            key = m.group(1)
            # У UDP нет суффикса порта: последние цифры IPv6 — часть ключа.
            port = m.groupdict().get("port")
            if port and ":" in key and not key.endswith("]") and not re.search(r"\[(?:HTTP|TLS)\]", line):
                key += port
            return " ".join(key.split())
    return None


def detect_phase_from_line(line: str, current: str) -> str | None:
    """js (dom.js): detectPhaseFromLine — донор-эвристика фазы из строки лога.

    LOCKED/PRELOADED → running; UNLOCKED → unlocked; RST/rotated → learning;
    SUCCESS/FAIL при idle/unlocked → learning.
    """
    if "PRELOADED:" in line or "🔒" in line or "LOCKED:" in line:
        return "running"
    if "🔓" in line or "UNLOCKED:" in line:
        return "unlocked"
    if "RST detected" in line or "rotated" in line.lower():
        return "learning"
    if "✓" in line or "SUCCESS:" in line or "✗" in line or "FAIL:" in line:
        if current in ("idle", "unlocked"):
            return "learning"
        return None
    return None


def group_stats(lines: list[str]) -> dict[str, Any]:
    """js: groupStats — счётчики группы для бейджей заголовка.

    ok/fail — по ✓/✗; locked — сумма «×N» из «· лок ×N» и heartbeat-лока
    «🔁 лок: host = strategy N ×M», без ×N — признак «залочено» (locked_marked);
    protos — теги «[HH:MM:SS] [PROTO]».
    """
    ok = fail = locked = 0
    locked_marked = False
    protos: list[str] = []
    for line in lines:
        if "✓" in line:
            ok += 1
        if "✗" in line:
            fail += 1
        m = RE_LOCK_X.search(line)
        if m:
            locked += int(m.group(1))
        elif "· лок" in line:
            locked_marked = True
        # heartbeat-лок раннера «🔁 лок: host = strategy N ×M» — отдельный паттерн
        hb = RE_HEARTBEAT.search(line)
        if hb:
            if hb.group(2):
                locked += int(hb.group(2))
            else:
                locked_marked = True
        pm = RE_PROTO_TAG.match(line)
        if pm and pm.group(1).upper() not in protos:
            protos.append(pm.group(1).upper())
    return {"ok": ok, "fail": fail, "locked": locked, "locked_marked": locked_marked, "protos": protos}


def probe_result_of(payload: Any) -> dict[str, Any] | None:
    """js (api.js): probeResultOf — результат пробы из ответа probes_check.

    Формы: {result}, {data: {result}}, {data: {…}}, сам объект результата.
    """
    if not isinstance(payload, dict):
        return None
    result = payload.get("result")
    if isinstance(result, dict):
        return result
    data = payload.get("data", payload)
    if isinstance(data, dict):
        result = data.get("result")
        if isinstance(result, dict):
            return result
        if "ok" in data or "detail" in data:
            return data
    return None


def build_groups(lines: list[str]) -> list[dict[str, Any]]:
    """js: buildGroups — подряд идущие строки одного домена → группа; прочее закрывает группу."""
    groups: list[dict[str, Any]] = []
    for line in lines:
        host = host_from_line(line)
        if groups and host and (groups[-1]["host"] or "").lower() == host.lower():
            groups[-1]["lines"].append(line)
        else:
            groups.append({"host": host, "lines": [line]})
    return groups


# ==== Шов к сервису ==============================================================
# Контракт: страницы импортируют orch.service.commands.get_service только чтобы
# построить op-callable. Импорт ленивый (внутри op), фабрика — перестыкуемая
# точка для тестов (фейковый call_service выполняет op синхронно и не должен
# поднимать реальный сервис-синглтон).


def _default_service_factory() -> Any:
    from orch.service.commands import get_service

    return get_service()


_service_factory: Callable[[], Any] = _default_service_factory


def _confirm_reset(parent: QtWidgets.QWidget | None) -> str | None:
    """Возвращает режим только при явном подтверждении."""
    dialog = QtWidgets.QDialog(parent)
    dialog.setWindowTitle("Сбросить обучение?")
    dialog.setMinimumWidth(420)
    layout = QtWidgets.QVBoxLayout(dialog)
    warning = QtWidgets.QLabel(
        "Будут удалены выученные стратегии, ручные закрепления и история обучения. "
        "Если основной движок запущен, он перезапустится."
    )
    warning.setWordWrap(True)
    layout.addWidget(warning)
    reorder = QtWidgets.QCheckBox("Пересчитать порядок стратегий")
    layout.addWidget(reorder)
    hint = QtWidgets.QLabel(
        "С галочкой стратегии выстроятся по убыванию процента успеха за прошлое обучение. "
        "Без неё порядок сохранится."
    )
    hint.setWordWrap(True)
    reorder.setAccessibleDescription(hint.text())
    layout.addWidget(hint)
    buttons = QtWidgets.QDialogButtonBox()
    reset = buttons.addButton("Сбросить обучение", QtWidgets.QDialogButtonBox.AcceptRole)
    cancel = buttons.addButton("Отмена", QtWidgets.QDialogButtonBox.RejectRole)
    reset.setAutoDefault(False)
    cancel.setDefault(True)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    cancel.setFocus()
    try:
        if dialog.exec() != QtWidgets.QDialog.Accepted:
            return None
        return "recalculate" if reorder.isChecked() else "keep"
    finally:
        dialog.deleteLater()


# ==== Страница ===================================================================


class OrchestratorPage(QtWidgets.QWidget):
    """Страница «Оркестратор»: статус-карточка + живой лог обучения."""

    def __init__(self, bridge: Any, call_service: Callable[..., None]) -> None:
        super().__init__()
        self._bridge = bridge
        self._call_service = call_service

        # ---- Состояние (порты переменных orchestrator.js) ---------------------
        self._full_lines: list[str] = []  # js: fullLines
        # Процесс-инициатор каждой строки буфера (docs/process-attribution.md §4):
        # список строго параллелен _full_lines (тот же append/trim), None — процесса нет.
        self._line_procs: list[str | None] = []
        self._domain_filter = ""  # js: domainFilter (lowercase)
        # js: logFilters — чипы; mode: any (OR) / all (AND)
        self._log_filters: dict[str, Any] = {
            "statuses": set(),
            "protos": set(),
            "procs": set(),
            # Категория direct (direct-проверки): по умолчанию ВЫКЛ — такие строки
            # скрыты (фидбек живой машины: шумят в общем логе обучения)
            "direct": False,
            "locked": False,
            # Экземпляр движка ([engines]): "" — все, иначе имя экземпляра
            "instance": "",
            "mode": "any",
        }
        self._last_group_ref: dict[str, Any] | None = None  # js: lastGroupRef
        self._log_settings = _log_group_settings()
        saved = self._log_settings.value(_EXPANDED_HOSTS_KEY, [], type=list)
        self._expanded_hosts = {s.strip().lower() for s in saved if isinstance(s, str) and s.strip()}
        self._empty_item: QtWidgets.QTreeWidgetItem | None = None
        self._status: dict[str, Any] | None = None  # js: state.status
        self._phase = "idle"  # js: state.phase
        self._checking_hosts: set[str] = set()  # js: checkingHosts (антидубль ⚡)

        # ---- Расшифровка стратегий (фидбек живой машины) ---------------------
        # Кэш по (askey, номер): конфиг пересобирается при старте движка, поэтому
        # кэш сбрасывается на переходе фазы в starting/running (см. _on_status).
        # None — негативный кэш (номера нет в блоке), повторно не спрашиваем.
        self._strategy_cache: dict[tuple[str, int], StrategyInfo | None] = {}
        # Строки, ждущие расшифровку одного и того же ключа (один вызов на ключ)
        self._strategy_waiters: dict[tuple[str, int], list[QtWidgets.QTreeWidgetItem]] = {}
        self._last_engine_phase: str | None = None

        # ---- Экземпляры движка ([engines], docs/engine-instances.md) ----------
        # Состояние рядов тумблеров в строке статуса: имя → {виджеты}. Набор
        # экземпляров и их статус приходят из /api/engines (и из ключа engines
        # в /api/status) — страница ничего не выдумывает.
        self._engine_rows: dict[str, dict[str, Any]] = {}
        self._engine_instance_names: list[str] = []  # имена из последнего ответа
        self._engine_primary_name: str | None = None  # primary-экземпляр сервиса
        self._engines_sig: tuple[Any, ...] | None = None  # подпись строк (без пересборки)
        self._engines_loaded_once = False  # ленивая загрузка по showEvent
        self._instance_chip_names: tuple[str, ...] = ()  # чипы, уже собранные
        self._instance_chip_primary: str | None = None
        self._engine_last_instances: dict[str, Any] = {}  # последний срез по экземплярам

        # Debounce-таймеры (js: debounce): start() перезапускает, срабатывает один
        self._filter_timer = QtCore.QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(FILTER_DEBOUNCE_MS)
        self._filter_timer.timeout.connect(self._apply_domain_filter)
        self._direct_ok_timer = QtCore.QTimer(self)
        self._direct_ok_timer.setSingleShot(True)
        self._direct_ok_timer.setInterval(DIRECT_OK_RELOAD_MS)
        self._direct_ok_timer.timeout.connect(self._reload_direct_ok)

        self._build_ui()
        self._connect_bridge()

        # Стартовая раскладка по текущей ширине (узкое окно → фильтры под логом)
        self._update_log_layout()

        # js: initOrchestrator — стартовое состояние
        self._apply_phase()
        self._apply_engine_status()
        self._rerender()
        self._reload_direct_ok()

    # ------------------------------------------------------------------ UI ----

    def _build_ui(self) -> None:
        from PySide6.QtGui import QFont

        # Локальные стили страницы: только геометрия/насыщенность (цвета — тема).
        # Включённый чип-фильтр виден акцентной рамкой темы и жирным текстом.
        self.setStyleSheet(CHIP_QSS)

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # Заголовок + описание страницы (index.html: page-title / page-desc)
        title = QtWidgets.QLabel("Оркестратор")
        title.setObjectName("pageTitle")
        f = title.font()
        f.setBold(True)
        f.setPointSize(f.pointSize() + 4)
        title.setFont(f)
        root.addWidget(title)

        desc = QtWidgets.QLabel(
            "Автотренировщик стратегий DPI-bypass: движок перехватывает соединения, "
            "перебирает стратегии и закрепляет удачные. Наученное состояние хранится "
            "и возвращается движку при каждом старте."
        )
        desc.setObjectName("pageDesc")
        desc.setWordWrap(True)
        root.addWidget(desc)

        # Инлайн-зона статуса: сюда падают «тосты» веба (успех/ошибка) и bridge.error
        self._lbl_status = QtWidgets.QLabel("")
        self._lbl_status.setObjectName("pageStatus")
        self._lbl_status.setWordWrap(True)
        root.addWidget(self._lbl_status)

        # ================= Карточка «Статус обучения» =========================
        card = QtWidgets.QFrame()
        card.setObjectName("card")
        card_layout = QtWidgets.QVBoxLayout(card)
        card_layout.setContentsMargins(12, 10, 12, 10)
        card_layout.setSpacing(8)
        root.addWidget(card)

        # Заголовок карточки + кнопки (Запуск/Остановка, Сбросить обучение)
        head = QtWidgets.QHBoxLayout()
        card_title = QtWidgets.QLabel("Статус обучения")
        ct_f = card_title.font()
        ct_f.setBold(True)
        card_title.setFont(ct_f)
        head.addWidget(card_title)
        head.addStretch(1)
        # Кнопки — с векторными иконками (QIcon), текст без эмодзи-глифов.
        self._btn_engine_toggle = QtWidgets.QPushButton("Запуск")
        self._btn_engine_toggle.setObjectName("btnEngineToggle")
        self._btn_engine_toggle.setIcon(self._vector_icon("play"))
        self._btn_engine_toggle.setIconSize(QtCore.QSize(16, 16))
        self._btn_engine_toggle.clicked.connect(self._toggle_engine)
        head.addWidget(self._btn_engine_toggle)
        self._btn_relearn = QtWidgets.QPushButton("Сбросить обучение")
        self._btn_relearn.setIcon(self._vector_icon("reset"))
        self._btn_relearn.setIconSize(QtCore.QSize(16, 16))
        self._btn_relearn.setToolTip("Очистить выученное и начать заново")
        self._btn_relearn.clicked.connect(self._relearn)
        head.addWidget(self._btn_relearn)
        card_layout.addLayout(head)
        # Собственный ряд не раздвигает мастер-кнопки даже при узком окне.
        self._engines_toggle_host = self._build_engines_toggle_host()
        card_layout.addWidget(self._engines_toggle_host)

        # Диагноз фазы: иконка + текст + пилюля статуса движка
        diag_row = QtWidgets.QHBoxLayout()
        self._frame_diagnosis = QtWidgets.QFrame()
        self._frame_diagnosis.setObjectName("orchDiagnosis")
        # QSS-хук фазы (веб: #orch-diagnosis[data-state])
        self._frame_diagnosis.setProperty("phaseState", "idle")
        diag_inner = QtWidgets.QHBoxLayout(self._frame_diagnosis)
        diag_inner.setContentsMargins(8, 6, 8, 6)
        diag_inner.setSpacing(8)
        self._lbl_diag_ico = QtWidgets.QLabel("⏸")
        ico_f = QFont(self._lbl_diag_ico.font())
        ico_f.setPointSize(max(ico_f.pointSize(), 14))
        self._lbl_diag_ico.setFont(ico_f)
        diag_inner.addWidget(self._lbl_diag_ico)
        self._lbl_diag_text = QtWidgets.QLabel("IDLE - ожидание соединений")
        # Переносимость текста даёт странице ужиматься в узкое окно (иначе
        # минимум статус-карточки не пускал вертикальную раскладку фильтров)
        self._lbl_diag_text.setWordWrap(True)
        diag_inner.addWidget(self._lbl_diag_text, 1)
        # Пилюля статуса движка (веб: топбар #status-pill; на странице — справа
        # от диагноза). QSS-хук: [pillState="running"|"stopped"|"transient"].
        self._lbl_pill = QtWidgets.QLabel("● Остановлен")
        self._lbl_pill.setObjectName("statusPill")
        self._lbl_pill.setProperty("pillState", "stopped")
        diag_inner.addWidget(self._lbl_pill)
        diag_row.addWidget(self._frame_diagnosis, 1)
        card_layout.addLayout(diag_row)

        # Лог-ID / PID (веб: #orch-status-meta)
        self._lbl_meta = QtWidgets.QLabel("")
        self._lbl_meta.setObjectName("orchStatusMeta")
        card_layout.addWidget(self._lbl_meta)

        # Чип «⚡ direct-ok: N» (веб: #orch-direct-ok; скрыт без числа)
        self._lbl_direct_ok = QtWidgets.QLabel("")
        self._lbl_direct_ok.setObjectName("directOkChip")
        self._lbl_direct_ok.setToolTip(
            "Целей, для которых прямой проход (baseline-проба) работает"
        )
        self._lbl_direct_ok.setVisible(False)
        card_layout.addWidget(self._lbl_direct_ok)

        # Легенда фаз (веб: #orch-legend); активная фаза — жирным + QSS-хук
        legend = QtWidgets.QHBoxLayout()
        legend.setSpacing(14)
        self._legend_items: list[tuple[QtWidgets.QLabel, str]] = []
        for state, text in (
            ("idle", "⏸ IDLE - ожидание"),
            ("learning", "🔄 LEARNING - перебор"),
            ("running", "✅ RUNNING - лучшие стратегии"),
            ("unlocked", "🔓 UNLOCKED - переобучение"),
        ):
            lbl = QtWidgets.QLabel(text)
            lbl.setProperty("legendState", state)
            lbl.setProperty("legendActive", False)
            # Перенос вместо жёсткой минимальной ширины: легенда не мешает
            # странице ужиматься (в узком окне — в две строки)
            lbl.setWordWrap(True)
            self._legend_items.append((lbl, state))
            legend.addWidget(lbl)
        legend.addStretch(1)
        card_layout.addLayout(legend)

        # ================= Карточка «Лог обучения» ============================
        log_card = QtWidgets.QFrame()
        log_card.setObjectName("card")
        log_layout = QtWidgets.QVBoxLayout(log_card)
        log_layout.setContentsMargins(12, 10, 12, 10)
        log_layout.setSpacing(8)
        root.addWidget(log_card, 1)  # лог растягивается

        log_head = QtWidgets.QHBoxLayout()
        log_title = QtWidgets.QLabel("Лог обучения")
        lt_f = log_title.font()
        lt_f.setBold(True)
        log_title.setFont(lt_f)
        log_head.addWidget(log_title)
        log_head.addStretch(1)
        self._btn_clear_log = QtWidgets.QPushButton("Очистить")
        self._btn_clear_log.setIcon(self._vector_icon("clear"))
        self._btn_clear_log.setIconSize(QtCore.QSize(16, 16))
        self._btn_clear_log.setToolTip("Очистить видимый лог")
        self._btn_clear_log.clicked.connect(self._clear_log)
        log_head.addWidget(self._btn_clear_log)
        log_layout.addLayout(log_head)

        # Вид лога: QTreeWidget (группы = топ-уровень, строки = дети).
        # Колонка 0 — строка/домен, колонка 1 — бейджи группы / «⚡» у FAIL-строк.
        # Тысячи строк держит спокойно; объединённые строки (uniformRowHeights).
        self._tree = QtWidgets.QTreeWidget()
        self._tree.setObjectName("orchLog")
        # Колонки: 0 — строка/домен, 1 — бейджи группы / «⚡» у FAIL-строк,
        # 2 — метка экземпляра движка ([engines]: строки не-primary приходят
        # с префиксом «[games] …», метку показываем отдельной колонкой).
        self._tree.setColumnCount(3)
        self._tree.setHeaderLabels(["", "", ""])
        self._tree.header().setVisible(False)
        self._tree.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self._tree.setUniformRowHeights(True)
        self._tree.setWordWrap(False)
        self._tree.setFont(QFont("Consolas", 9))
        self._tree.setColumnWidth(0, 540)
        self._tree.setColumnWidth(1, 160)
        self._tree.setColumnWidth(2, 120)
        self._tree.itemClicked.connect(self._on_tree_item_clicked)
        self._tree.itemExpanded.connect(self._on_group_toggled)
        self._tree.itemCollapsed.connect(self._on_group_toggled)

        # Строка «показано N из M» + текст текущего фильтра — прямо над логом,
        # чтобы состояние фильтрации было видно, не глядя в колонку справа.
        state_row = QtWidgets.QHBoxLayout()
        state_row.setSpacing(8)
        self._lbl_counter = QtWidgets.QLabel("")  # js: #orch-log-counter
        self._lbl_counter.setObjectName("orchLogCounter")
        state_row.addWidget(self._lbl_counter)
        self._lbl_filter_state = QtWidgets.QLabel("")
        self._lbl_filter_state.setObjectName("orchFilterState")
        self._lbl_filter_state.setWordWrap(True)
        state_row.addWidget(self._lbl_filter_state, 1)
        log_layout.addLayout(state_row)

        # Лог ≈2/3 ширины + колонка фильтров справа (QSplitter: пользователь может
        # подвинуть границу). Узкое окно — ориентация переключается на вертикальную
        # (фильтры под логом), см. resizeEvent/_update_log_layout.
        self._log_splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        self._log_splitter.setObjectName("logSplitter")
        self._log_splitter.setChildrenCollapsible(False)
        self._log_splitter.setHandleWidth(8)
        self._log_splitter.addWidget(self._tree)  # лог (stretch 2)
        self._filters_panel = self._build_filters_panel()
        # Панель фильтров — НАПРЯМУЮ в сплиттере, без QScrollArea-обёртки.
        # У страницы уже есть свой скролл (QScrollArea#pageScroll в window.py):
        # при нехватке высоты растёт и скроллится страница, а панель держит
        # честный минимум своего лэйаута — чипы не давятся в ноль. Обёртка же
        # давала двойной скролл: сплиттер отдавал ей ~169px, панель была
        # запинена минимумом 309px — ползунок торчал всегда, а widgetResizable
        # растягивал чипы на всю ширину вьюпорта. Ширину колонки задаём в
        # _apply_log_layout; высоту панели не занижаем никогда.
        self._log_splitter.addWidget(self._filters_panel)  # фильтры (stretch 1)
        self._log_splitter.setStretchFactor(0, 2)
        self._log_splitter.setStretchFactor(1, 1)
        self._log_splitter.setSizes([720, 340])
        log_layout.addWidget(self._log_splitter, 1)

    # ------------------------------------------- экземпляры движка ([engines]) ---

    def _build_engines_toggle_host(self) -> QtWidgets.QWidget:
        """Две независимые колонки: обновление games не пересоздаёт Pass First."""
        host = QtWidgets.QWidget()
        host.setObjectName("enginesToggleHost")
        row = QtWidgets.QHBoxLayout(host)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(24)
        self._engines_rows_box = QtWidgets.QVBoxLayout()
        self._engines_rows_box.setSpacing(4)
        self._engines_rows_box.setAlignment(QtCore.Qt.AlignTop)
        row.addLayout(self._engines_rows_box)
        self._add_unavailable_games("Загрузка…")

        self._pass_first = QtWidgets.QCheckBox("Pass First")
        self._pass_first.setObjectName("set-pass-first")
        hint = (
            "Сначала без изменений только для TCP с известным PID, именем цели и двусторонним захватом. "
            "После сброса TCP (RST) до ответа у того же процесса есть 15 с на один повтор "
            "к той же цели по обычным правилам. Молчание не считается отказом. "
            "UDP, неизвестный PID и односторонние профили работают штатно."
        )
        self._pass_first.setToolTip(hint)
        self._pass_first.setAccessibleDescription(hint)
        self._pass_first_saved = False
        self._pass_first_busy = False
        self._pass_first_active: tuple[Any, ...] | None = None
        self._pass_first_status = QtWidgets.QLabel()
        self._pass_first_status.setObjectName("pass-first-status")
        self._pass_first_status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self._pass_first_status.setWordWrap(True)
        self._pass_first_retry = QtWidgets.QPushButton("Повторить чтение")
        self._pass_first_retry.setObjectName("pass-first-retry")
        self._pass_first_refresh = False
        self._pass_first.setEnabled(False)
        self._pass_first_retry.hide()
        self._pass_first.clicked.connect(lambda checked: self._sync_pass_first(checked))
        self._pass_first_retry.clicked.connect(lambda: self._sync_pass_first())
        pass_column = QtWidgets.QVBoxLayout()
        pass_column.setSpacing(2)
        pass_column.setAlignment(QtCore.Qt.AlignTop)
        pass_column.addWidget(self._pass_first)
        pass_column.addWidget(self._pass_first_status)
        pass_column.addWidget(self._pass_first_retry, 0, QtCore.Qt.AlignLeft)
        row.addLayout(pass_column, 1)
        return host

    def _add_unavailable_games(self, reason: str, *, retry: bool = False) -> None:
        """Пояснение вместо скрытия. У заглушки нет обработчика записи."""
        block = QtWidgets.QWidget()
        box = QtWidgets.QVBoxLayout(block)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(2)
        toggle = QtWidgets.QCheckBox("Игровой фильтр")
        toggle.setObjectName("engineToggle-games")
        toggle.setEnabled(False)
        toggle.setAccessibleDescription(reason)
        box.addWidget(toggle)
        label = QtWidgets.QLabel(reason)
        label.setObjectName("engineState-games")
        box.addWidget(label)
        if retry:
            button = QtWidgets.QPushButton("Повторить чтение")
            button.setObjectName("engineRetry-games")
            button.clicked.connect(lambda: self._reload_engines())
            box.addWidget(button)
        self._engines_rows_box.addWidget(block)

    @staticmethod
    def _pass_first_text(data: dict[str, Any]) -> str:
        """Галочка — выбор для запуска, активный режим сообщает только сервис."""
        runtime = data.get("runtime")
        modes = {
            "on": "вкл",
            "off": "выкл",
            "mixed": "разные режимы",
            "stopped": "движок остановлен",
            "unsupported": "нет подходящих экземпляров",
        }
        current = modes.get(runtime, "неизвестно") if isinstance(runtime, str) else "неизвестно"
        saved = "вкл." if data["enabled"] else "выкл."
        text = f"Сейчас: {current}. Сохранено: {saved}"
        if data["restart_required"]:
            text += " Для применения перезапустите движок."
        if isinstance(runtime, str) and (runtime in modes or runtime == "unknown"):
            text += "\nТолько TCP · UDP штатно"
        return text

    def _sync_pass_first(self, enabled: bool | None = None) -> None:
        """Отдельная настройка: показываем только подтверждённое сервисом значение."""
        if self._pass_first_busy:
            if enabled is None:
                self._pass_first_refresh = True
            return
        self._pass_first_busy = True
        saving = enabled is not None
        self._pass_first.setEnabled(False)
        self._pass_first.setChecked(self._pass_first_saved)
        self._pass_first_retry.hide()
        self._pass_first_status.setText("Сохранение…" if saving else "Загрузка…")

        def _op() -> dict[str, Any]:
            svc = _service_factory()
            return svc.pass_first_save({"enabled": enabled}) if saving else svc.pass_first_status()

        def _error(text: str) -> None:
            self._pass_first_busy = False
            prefix = "Сохранение не подтверждено. " if saving else ""
            self._pass_first_status.setText(prefix + (str(text).strip() or "Нет данных").splitlines()[0])
            self._pass_first_retry.show()
            self._pass_first_refresh = False

        def _done(payload: Any) -> None:
            data = self._payload_data(payload)
            if (
                not isinstance(data, dict)
                or data.get("ok") is False
                or not isinstance(data.get("enabled"), bool)
                or not isinstance(data.get("restart_required"), bool)
                or (saving and data["enabled"] is not enabled)
            ):
                _error("Состояние Pass First неизвестно.")
                return
            self._pass_first_busy = False
            self._pass_first_saved = data["enabled"]
            self._pass_first.setChecked(self._pass_first_saved)
            self._pass_first.setEnabled(True)
            self._pass_first_status.setText(self._pass_first_text(data))
            if self._pass_first_refresh:
                self._pass_first_refresh = False
                self._sync_pass_first()

        self._call_service(_op, _done, _error)

    def _make_engine_row(
        self, name: str, engine: Any, primary: str | None
    ) -> QtWidgets.QWidget | None:
        """Компактный ряд не-primary экземпляра: ОДИН чекбокс + статус/ошибка.

        Primary («general») ряда не имеет вовсе (None): он управляется
        мастером «Запуск/Остановка», его состояние — топ-статус.
        Per-instance кнопок Старт/Стоп/Рестарт нет: включение
        тумблера и есть старт/стоп экземпляра поверх неизменного общего
        фильтра (docs/engine-instances.md «Постоянное деление»).
        """
        if primary and name == primary:
            return None
        data = engine if isinstance(engine, dict) else {}
        title = instance_label(name, primary) or name
        enabled = bool(data.get("enabled"))
        running = bool(data.get("running"))
        pid = data.get("pid")
        last_error = str(data.get("last_error") or "")

        row = QtWidgets.QWidget()
        row.setObjectName(f"engineRow-{name}")
        lay = QtWidgets.QVBoxLayout(row)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)

        toggle_text = {"games": "Игровой фильтр"}.get(name) or title
        toggle = QtWidgets.QCheckBox(toggle_text)
        toggle.setObjectName(f"engineToggle-{name}")
        toggle.setToolTip(
            "Вкл = движок фильтрует и игровые порты отдельным экземпляром "
            "поверх неизменного общего фильтра. Состояние сохраняется в "
            "config.toml."
        )
        toggle.setChecked(enabled)  # до connect: программный checked не шлёт запрос
        toggle.clicked.connect(
            lambda checked=False, n=name: self._engine_instance_toggle(n, bool(checked))
        )
        lay.addWidget(toggle)

        state_text = "работает" if running else "остановлен"
        if running and pid:
            state_text = f"{state_text} · PID: {pid}"
        state_lbl = QtWidgets.QLabel(state_text)
        state_lbl.setObjectName(f"engineState-{name}")
        state_lbl.setProperty("instanceState", "running" if running else "stopped")

        err_lbl = QtWidgets.QLabel(f"ошибка: {last_error}" if last_error else "")
        err_lbl.setObjectName(f"engineError-{name}")
        err_lbl.setWordWrap(True)

        lay.addWidget(state_lbl)
        lay.addWidget(err_lbl, 1)
        # Видимость ставим ПОСЛЕ вставки в раскладку: у неподключённого виджета
        # setVisible(True) ставит «явный показ», и после reparent он остаётся
        # скрытым (Qt скрывает виджет при смене родителя).
        err_lbl.setVisible(bool(last_error))

        self._engine_rows[name] = {
            "row": row,
            "toggle": toggle,
            "state": state_lbl,
            "error": err_lbl,
        }
        return row

    # --------------------------------------------------- колонка фильтров ----

    def _build_filters_panel(self) -> QtWidgets.QFrame:
        """Колонка фильтров справа от лога: домен, категории, режим, сброс.

        Держим её вне прокручиваемого дерева лога — при листании лога фильтры
        остаются на месте. Стили чипов — CHIP_QSS (геометрия/жирность, цвета
        из theme.qss): включённый чип виден рамкой и жирным текстом.
        """
        panel = QtWidgets.QFrame()
        panel.setObjectName("logFilters")
        box = QtWidgets.QVBoxLayout(panel)
        box.setContentsMargins(10, 8, 10, 8)
        box.setSpacing(8)

        head = QtWidgets.QHBoxLayout()
        head.setSpacing(6)
        title = QtWidgets.QLabel("Фильтры")
        t_f = title.font()
        t_f.setBold(True)
        title.setFont(t_f)
        head.addWidget(title)
        head.addStretch(1)
        self._btn_reset_filters = QtWidgets.QPushButton("Сбросить")
        self._btn_reset_filters.setObjectName("miniIconButton")
        self._btn_reset_filters.setIcon(self._vector_icon("reset"))
        self._btn_reset_filters.setIconSize(QtCore.QSize(14, 14))
        self._btn_reset_filters.setToolTip("Сбросить все фильтры (чипы, домен, режим)")
        self._btn_reset_filters.clicked.connect(self._reset_all_filters)
        head.addWidget(self._btn_reset_filters)
        box.addLayout(head)

        # Домен
        domain_row = QtWidgets.QHBoxLayout()
        domain_row.setSpacing(4)
        domain_lbl = QtWidgets.QLabel("Домен:")
        domain_row.addWidget(domain_lbl)
        self._edit_filter = QtWidgets.QLineEdit()
        self._edit_filter.setPlaceholderText("например: youtube.com")
        self._edit_filter.setClearButtonEnabled(False)
        self._edit_filter.textChanged.connect(self._on_filter_text_changed)
        domain_row.addWidget(self._edit_filter, 1)
        self._btn_filter_clear = QtWidgets.QPushButton("")
        self._btn_filter_clear.setObjectName("miniIconButton")
        self._btn_filter_clear.setIcon(self._vector_icon("close"))
        self._btn_filter_clear.setIconSize(QtCore.QSize(12, 12))
        self._btn_filter_clear.setFixedSize(26, 26)
        self._btn_filter_clear.setToolTip("Сбросить домен")
        self._btn_filter_clear.clicked.connect(self._clear_domain_filter)
        domain_row.addWidget(self._btn_filter_clear)
        box.addLayout(domain_row)

        # Чипы-категории. Иконки — векторные (QPainter), без эмодзи-глифов:
        # на живой машине те рендерились размытыми.
        self._chip_map: dict[QtWidgets.QPushButton, tuple[str, str]] = {}
        chips_grid = QtWidgets.QGridLayout()
        chips_grid.setContentsMargins(0, 0, 0, 0)
        chips_grid.setHorizontalSpacing(6)
        chips_grid.setVerticalSpacing(6)
        chip_specs = (
            ("status", "success", "успех", "check", "Только успехи"),
            ("status", "fail", "провал", "cross", "Только провалы"),
            ("locked", "", "лок", "lock", "Только строки с локами"),
            ("proto", "tls", "TLS", None, "Только TLS-строки"),
            ("proto", "http", "HTTP", None, "Только HTTP-строки"),
            ("proto", "other", "UDP/др.", None, "UDP, QUIC и прочие"),
            ("direct", "", "direct", "bolt", "Строки direct-проверок (⚡) — скрыты по умолчанию"),
        )
        for index, (kind, value, text, icon, tip) in enumerate(chip_specs):
            chip = self._make_chip(kind, value, text, icon, tip)
            chips_grid.addWidget(chip, index // 2, index % 2)
            self._chip_map[chip] = (kind, value)
        chips_grid.setColumnStretch(0, 1)
        chips_grid.setColumnStretch(1, 1)
        box.addLayout(chips_grid)

        # Экземпляр движка ([engines]): строки не-primary приходят с префиксом
        # «[games] …», их метка видна и в колонке лога, и здесь — фильтром.
        # Ряд появляется только когда сервис сообщил имена экземпляров (иначе
        # фильтровать нечего: фича выключена, лог один).
        self._frame_instance_filter = QtWidgets.QFrame()
        self._frame_instance_filter.setObjectName("logInstanceFilter")
        inst_box = QtWidgets.QVBoxLayout(self._frame_instance_filter)
        inst_box.setContentsMargins(0, 0, 0, 0)
        inst_box.setSpacing(4)
        inst_title = QtWidgets.QLabel("Экземпляр:")
        inst_box.addWidget(inst_title)
        self._instance_chip_group = QtWidgets.QButtonGroup(self)
        self._instance_chip_group.setExclusive(True)
        self._instance_chips: dict[str, QtWidgets.QPushButton] = {}
        self._instance_chip_box = QtWidgets.QVBoxLayout()
        self._instance_chip_box.setContentsMargins(0, 0, 0, 0)
        self._instance_chip_box.setSpacing(4)
        inst_box.addLayout(self._instance_chip_box)
        # Чип «все» есть всегда; чипы экземпляров добавляются по данным сервиса.
        self._instance_chip_all = self._make_instance_chip("", "все", "Все экземпляры")
        self._instance_chip_all.setChecked(True)
        self._frame_instance_filter.setVisible(False)
        box.addWidget(self._frame_instance_filter)

        # Чипы процессов (docs/process-attribution.md §4): набор заранее неизвестен —
        # появляются по мере встречи строк с pid; в колонке идут столбиком.
        proc_lbl = QtWidgets.QLabel("Процессы:")
        box.addWidget(proc_lbl)
        self._proc_chips: dict[str, QtWidgets.QPushButton] = {}
        self._proc_box = QtWidgets.QVBoxLayout()
        self._proc_box.setContentsMargins(0, 0, 0, 0)
        self._proc_box.setSpacing(4)
        box.addLayout(self._proc_box)

        # Тумблер режима совпадения: любой (OR) / все (AND). «Подсвечен» при
        # 2+ активных фильтрах (веб: .seg-toggle.enabled — только визуал).
        mode_row = QtWidgets.QHBoxLayout()
        mode_row.setSpacing(6)
        mode_lbl = QtWidgets.QLabel("Режим:")
        mode_row.addWidget(mode_lbl)
        self._frame_mode_toggle = QtWidgets.QFrame()
        self._frame_mode_toggle.setObjectName("logModeToggle")
        self._frame_mode_toggle.setProperty("filtersActive", False)
        mode_inner = QtWidgets.QHBoxLayout(self._frame_mode_toggle)
        mode_inner.setContentsMargins(0, 0, 0, 0)
        mode_inner.setSpacing(0)
        self._mode_group = QtWidgets.QButtonGroup(self)
        self._mode_group.setExclusive(True)
        self._btn_mode_any = QtWidgets.QPushButton("любой")
        self._btn_mode_any.setObjectName("logModeBtn")
        self._btn_mode_any.setCheckable(True)
        self._btn_mode_any.setChecked(True)
        self._btn_mode_any.setToolTip(
            "Показывать строки, совпавшие хотя бы с одним активным фильтром"
        )
        self._btn_mode_all = QtWidgets.QPushButton("все")
        self._btn_mode_all.setObjectName("logModeBtn")
        self._btn_mode_all.setCheckable(True)
        self._btn_mode_all.setToolTip(
            "Показывать строки, совпавшие со всеми активными фильтрами"
        )
        self._btn_mode_any.clicked.connect(lambda: self._set_mode("any"))
        self._btn_mode_all.clicked.connect(lambda: self._set_mode("all"))
        self._mode_group.addButton(self._btn_mode_any)
        self._mode_group.addButton(self._btn_mode_all)
        mode_inner.addWidget(self._btn_mode_any)
        mode_inner.addWidget(self._btn_mode_all)
        mode_row.addWidget(self._frame_mode_toggle)
        mode_row.addStretch(1)
        box.addLayout(mode_row)

        box.addStretch(1)
        return panel

    def _make_chip(
        self,
        kind: str,
        value: str,
        text: str,
        icon: str | None,
        tip: str,
    ) -> QtWidgets.QPushButton:
        """Чип-фильтр с векторной иконкой (без эмодзи-глифов)."""
        chip = QtWidgets.QPushButton(text)
        chip.setObjectName("chipToggle")
        chip.setCheckable(True)
        # Компактный чип: ширина по sizeHint, а не на всю колонку — не
        # растягивается в «пилюлю» и не обрезается по тексту (при :checked
        # чип чуть шире — sizeHint пересчитается, т.к. политика Maximum).
        chip.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Maximum, QtWidgets.QSizePolicy.Policy.Fixed
        )
        if icon:
            chip.setIcon(self._vector_icon(icon))
            chip.setIconSize(QtCore.QSize(14, 14))
        if tip:
            chip.setToolTip(tip)
        chip.toggled.connect(lambda _checked, b=chip: self._on_chip_toggled(b))
        return chip

    # --------------------------------------------------- иконки / раскладка ---

    def _vector_icon(self, kind: str, size: int = 16) -> "QtGui.QIcon":
        """Векторная иконка из QPainter-путей (без эмодзи-глифов).

        На живой машине emoji-глифы рендерились размытыми/пиксельными (в т.ч.
        «↻» в «Сбросить обучение»). Рисуем в нужном размере с учётом device
        pixel ratio — чётко на любом DPI. Цвет — из палитры (ButtonText), т.е.
        из темы, без хардкода.
        """
        from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

        scale = max(1.0, float(self.devicePixelRatioF()))
        px = int(round(size * scale))
        pixmap = QPixmap(px, px)
        pixmap.fill(QtCore.Qt.GlobalColor.transparent)
        pixmap.setDevicePixelRatio(scale)
        painter = QPainter(pixmap)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            color = self.palette().color(self.foregroundRole())
            if not color.isValid():
                color = QColor(QtCore.Qt.GlobalColor.lightGray)
            pen = QPen(color)
            pen.setWidthF(max(1.4, size / 11.0))
            pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            s = float(size)  # рабочая сторона в логических пикселях
            m = s / 16.0  # масштаб относительно базовой сетки 16×16

            def pt(x: float, y: float) -> QtCore.QPointF:
                return QtCore.QPointF(x * m, y * m)

            if kind == "play":  # треугольник
                path = QPainterPath(pt(4.5, 3.0))
                path.lineTo(pt(12.5, 8.0))
                path.lineTo(pt(4.5, 13.0))
                path.closeSubpath()
                painter.setBrush(color)
                painter.drawPath(path)
            elif kind == "stop":  # квадрат
                painter.setBrush(color)
                painter.drawRoundedRect(
                    QtCore.QRectF(4.0 * m, 4.0 * m, 8.0 * m, 8.0 * m), 1.2 * m, 1.2 * m
                )
            elif kind == "reset":  # круговая стрелка
                painter.drawArc(
                    QtCore.QRectF(3.2 * m, 3.2 * m, 9.6 * m, 9.6 * m),
                    45 * 16,
                    280 * 16,
                )
                arrow = QPainterPath(pt(11.6, 2.4))
                arrow.lineTo(pt(12.6, 6.0))
                arrow.lineTo(pt(9.0, 5.2))
                arrow.closeSubpath()
                painter.setBrush(color)
                painter.drawPath(arrow)
            elif kind == "clear":  # корзина
                painter.drawLine(pt(3.0, 4.6), pt(13.0, 4.6))
                painter.drawLine(pt(6.4, 4.4), pt(6.9, 2.6))
                painter.drawLine(pt(6.9, 2.6), pt(9.1, 2.6))
                painter.drawLine(pt(9.1, 2.6), pt(9.6, 4.4))
                painter.drawRoundedRect(
                    QtCore.QRectF(4.4 * m, 4.8 * m, 7.2 * m, 8.6 * m), 1.4 * m, 1.4 * m
                )
                painter.drawLine(pt(6.8, 7.0), pt(6.8, 11.2))
                painter.drawLine(pt(9.2, 7.0), pt(9.2, 11.2))
            elif kind in ("close", "cross"):  # крестик
                painter.drawLine(pt(4.4, 4.4), pt(11.6, 11.6))
                painter.drawLine(pt(11.6, 4.4), pt(4.4, 11.6))
            elif kind == "check":  # галочка
                painter.drawPolyline([pt(3.2, 8.6), pt(6.6, 12.0), pt(12.8, 4.6)])
            elif kind == "bolt":  # молния (direct)
                path = QPainterPath(pt(9.2, 1.6))
                path.lineTo(pt(4.2, 8.8))
                path.lineTo(pt(7.4, 8.8))
                path.lineTo(pt(6.8, 14.4))
                path.lineTo(pt(11.8, 7.2))
                path.lineTo(pt(8.6, 7.2))
                path.closeSubpath()
                painter.setBrush(color)
                painter.drawPath(path)
            elif kind == "lock":  # замок
                painter.drawArc(
                    QtCore.QRectF(5.0 * m, 2.4 * m, 6.0 * m, 6.4 * m), 0, 180 * 16
                )
                painter.drawRoundedRect(
                    QtCore.QRectF(3.6 * m, 6.6 * m, 8.8 * m, 7.0 * m), 1.4 * m, 1.4 * m
                )
            else:  # неизвестный тип — пустая иконка не нужна, рисуем точку
                painter.setBrush(color)
                painter.drawEllipse(QtCore.QPointF(8.0 * m, 8.0 * m), 2.0 * m, 2.0 * m)
        finally:
            painter.end()
        return QIcon(pixmap)

    def _update_log_layout(self, width: int | None = None) -> None:
        """Адаптация раскладки: лог+фильтры справа ↔ фильтры под логом.

        Гистерезис: в колонку справа возвращаемся только при явном запасе
        ширины (LOG_SPLIT_RESTORE_WIDTH > LOG_STACK_MIN_WIDTH), иначе на границе
        раскладка дёргалась бы туда-обратно при каждом ресайзе.
        """
        if width is None:
            width = self.width()
        vertical = self._log_splitter.orientation() == QtCore.Qt.Orientation.Vertical
        if not vertical and width < LOG_STACK_MIN_WIDTH:
            vertical = True
        elif vertical and width >= LOG_SPLIT_RESTORE_WIDTH:
            vertical = False
        self._apply_log_layout(vertical)

    def _apply_log_layout(self, vertical: bool) -> None:
        """Применить ориентацию сплиттера и минимальную ШИРИНУ частей.

        Высоту панели фильтров не занижаем никогда: её минимум = минимуму
        контента лэйаута, и тогда при нехватке высоты страница целиком уходит
        в скролл #pageScroll (window.py), а чипы не давятся в ноль. Заниженный
        минимум (старый код: setMinimumHeight(0/140)) позволял сплиттеру
        сжать панель ниже минимума контента — чипы получали h=0.
        """
        if vertical:
            self._log_splitter.setOrientation(QtCore.Qt.Orientation.Vertical)
            self._filters_panel.setMinimumWidth(0)
            self._tree.setMinimumWidth(0)
            self._log_splitter.setSizes([420, 220])
        else:
            self._log_splitter.setOrientation(QtCore.Qt.Orientation.Horizontal)
            self._filters_panel.setMinimumWidth(FILTERS_COLUMN_MIN_WIDTH)
            self._tree.setMinimumWidth(LOG_COLUMN_MIN_WIDTH)
            total = max(self._log_splitter.width(), LOG_COLUMN_MIN_WIDTH + FILTERS_COLUMN_MIN_WIDTH)
            log_part = int(total * 2 / 3)
            self._log_splitter.setSizes([log_part, total - log_part])

    def resizeEvent(self, event: "QtGui.QResizeEvent") -> None:  # noqa: N802 (Qt)
        super().resizeEvent(event)
        self._update_log_layout(event.size().width())

    # ------------------------------------------------------- подписки bridge --

    def _connect_bridge(self) -> None:
        """Подписки на сигналы bridge (веб: subscribe(...) в initOrchestrator).

        lock/unlock страница не слушает — как и orchestrator.js: LOCKED/UNLOCKED
        приходят строками лога и влияют на группировку через host_from_line.
        """
        self._bridge.status.connect(self._on_status)
        self._bridge.log.connect(self._on_log)
        self._bridge.error.connect(self._on_error)
        # Чип direct-ok обновляем по событиям проб (debounce 500 мс)
        self._bridge.probe_result.connect(self._schedule_direct_ok_reload)
        self._bridge.probe_cycle.connect(self._schedule_direct_ok_reload)
        self._bridge.direct_ok.connect(self._schedule_direct_ok_reload)

    # ---- Обработчики bridge -------------------------------------------------

    def _on_status(self, payload: Any) -> None:
        """bridge.status → state.status + фаза (веб: events.js applyStatus).

        Движок остановлен (running=false, phase=stopped) → гасим фазу в idle.
        """
        st = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
        if not isinstance(st, dict):
            return
        previous = self._status or {}
        self._status = st
        engines = st.get("engines")
        instances = engines.get("instances") if isinstance(engines, dict) else None
        changed = False
        if isinstance(instances, dict):
            active = tuple(sorted(
                (str(name), spec.get("pid")) for name, spec in instances.items()
                if isinstance(spec, dict) and spec.get("running")
            ))
            changed = active != self._pass_first_active
            self._pass_first_active = active
        primary_changed = st.get("phase") in ("running", "stopped") and (
            st.get("phase") != previous.get("phase") or st.get("pid") != previous.get("pid")
        )
        if self._engines_loaded_once and (changed or primary_changed):
            self._sync_pass_first()
        if st.get("running") is False and st.get("phase") == "stopped":
            self._phase = "idle"
        # Конфиг движка пересобирается при каждом старте (priors-перестановка
        # номеров, каталог стратегий) — прежние расшифровки невалидны.
        phase = st.get("phase")
        if phase in ("starting", "running") and phase != self._last_engine_phase:
            self._strategy_cache.clear()
            self._strategy_waiters.clear()
        self._last_engine_phase = phase if isinstance(phase, str) else None
        # Экземпляры движка ([engines]): статус уже содержит их состояния —
        # отдельный запрос не нужен (никаких новых опросов сверх bridge).
        if isinstance(engines, dict):
            self._apply_engines_payload(engines)
        self._apply_engine_status()
        self._apply_phase()

    def _on_log(self, payload: Any) -> None:
        """bridge.log → фаза (донор-эвристика) + appendLine (веб: subscribe("log"))."""
        line = payload.get("line") if isinstance(payload, dict) else payload
        if line:
            line = str(line)
            nxt = detect_phase_from_line(line, self._phase)
            if nxt:
                self._phase = nxt
            self._append_line(line, proc_from_payload(payload))
        self._apply_phase()

    def _on_error(self, payload: Any) -> None:
        """bridge.error → инлайн-зона статуса (веб: toast(message, "error"))."""
        if isinstance(payload, dict):
            message = str(payload.get("message") or "Ошибка оркестратора")
        else:
            message = str(payload or "Ошибка оркестратора")
        self._show_status_message(message, "error")

    def _schedule_direct_ok_reload(self, _payload: Any = None) -> None:
        """Debounce 500 мс обновления чипа direct-ok (веб: scheduleDirectOkReload)."""
        self._direct_ok_timer.start()

    # ---- Фильтры (веб: lineChecks / matchesFilter / updateModeToggle) --------

    def _line_checks(self, line: str, lower: str, proc: str | None = None) -> list[bool]:
        """js: lineChecks — предикаты активных фильтров (пустой список = нет фильтров)."""
        checks: list[bool] = []
        if self._log_filters["statuses"]:
            checks.append(
                any(
                    ("✓" in line if s == "success" else "✗" in line)
                    for s in self._log_filters["statuses"]
                )
            )
        if self._log_filters["protos"]:
            def proto_match(p: str) -> bool:
                if p == "tls":
                    return "[TLS]" in line
                if p == "http":
                    return "[HTTP]" in line
                return bool(PROTO_OTHER_RE.search(line))

            checks.append(any(proto_match(p) for p in self._log_filters["protos"]))
        if self._log_filters["procs"]:
            # Строка без процесса (поставочный движок / INFO) не проходит фильтр.
            checks.append(proc is not None and proc in self._log_filters["procs"])
        # Категория direct — НЕ предикат-фильтр: чип управляет только видимостью
        # direct-строк (по умолчанию скрыты, см. _matches_filter); остальные
        # строки лога он не прячет.
        if self._log_filters["locked"]:
            checks.append("· лок" in line or "🔁 лок:" in line)
        # Экземпляр движка ([engines]): предикат-фильтр по метке строки
        if self._log_filters["instance"]:
            checks.append(self._line_instance(line) == self._log_filters["instance"])
        if self._domain_filter:
            checks.append(self._domain_filter in lower)
        return checks

    def _matches_filter(self, text: str, proc: str | None = None) -> bool:
        """js: matchesFilter — режим any (ИЛИ) / all (И); direct скрыт по умолчанию."""
        if is_direct_line(text) and not self._log_filters["direct"]:
            # Строки direct-проверок по умолчанию СКРЫТЫ (независимо от режима)
            return False
        checks = self._line_checks(text, text.lower(), proc)
        if not checks:
            return True
        if self._log_filters["mode"] == "any":
            return any(checks)
        return all(checks)

    def _line_proc_at(self, index: int) -> str | None:
        """Процесс строки буфера по индексу (списки выровнены; страховка от рассинхрона)."""
        return self._line_procs[index] if index < len(self._line_procs) else None

    def _update_mode_toggle(self) -> None:
        """js: updateModeToggle — «активен» при 2+ активных фильтрах (визуал)."""
        active = (
            len(self._log_filters["statuses"])
            + len(self._log_filters["protos"])
            + len(self._log_filters["procs"])
            + (1 if self._log_filters["locked"] else 0)
            + (1 if self._log_filters["instance"] else 0)
            + (1 if self._domain_filter else 0)
        )
        self._frame_mode_toggle.setProperty("filtersActive", active >= 2)
        self._refresh_style(self._frame_mode_toggle)

    def _on_filter_text_changed(self, _text: str) -> None:
        """Debounce 150 мс домен-фильтра (веб: debounce(…, 150))."""
        self._filter_timer.start()

    def _apply_domain_filter(self) -> None:
        self._domain_filter = self._edit_filter.text().strip().lower()
        self._update_mode_toggle()
        self._rerender()
        self._scroll_log_to_bottom()

    def _clear_domain_filter(self) -> None:
        """Кнопка «✕»: сброс фильтра без debounce (веб: #orch-filter-clear)."""
        self._edit_filter.blockSignals(True)
        self._edit_filter.clear()
        self._edit_filter.blockSignals(False)
        self._domain_filter = ""
        self._update_mode_toggle()
        self._rerender()

    def _on_chip_toggled(self, chip: QtWidgets.QPushButton) -> None:
        """Чипы-фильтры: статус, лок, протокол, процесс, direct (веб: .chip-toggle)."""
        kind, value = self._chip_map[chip]
        active = chip.isChecked()
        if kind == "locked":
            self._log_filters["locked"] = active
        elif kind == "direct":
            # Категория direct: выключен → такие строки скрыты (по умолчанию)
            self._log_filters["direct"] = active
        elif kind == "proc":
            target = self._log_filters["procs"]
            if active:
                target.add(value)
            else:
                target.discard(value)
        else:
            target = self._log_filters["statuses" if kind == "status" else "protos"]
            if active:
                target.add(value)
            else:
                target.discard(value)
        self._update_chip_style(chip)
        self._update_mode_toggle()
        self._rerender()
        self._scroll_log_to_bottom()

    @staticmethod
    def _update_chip_style(chip: QtWidgets.QPushButton) -> None:
        """Визуальный признак включённого чипа (плюс QSS :checked из CHIP_QSS)."""
        font = chip.font()
        font.setBold(chip.isChecked())
        chip.setFont(font)
        chip.setProperty("chipActive", chip.isChecked())
        style = chip.style()
        style.unpolish(chip)
        style.polish(chip)

    # ---- Чипы экземпляров ([engines], docs/engine-instances.md §Логи) --------

    def _make_instance_chip(self, name: str, text: str, tip: str) -> QtWidgets.QPushButton:
        """Чип фильтра по экземпляру: "" — все, иначе имя экземпляра."""
        chip = QtWidgets.QPushButton(text)
        chip.setObjectName("chipToggle")
        chip.setCheckable(True)
        chip.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Maximum, QtWidgets.QSizePolicy.Policy.Fixed
        )
        chip.setToolTip(tip)
        chip.clicked.connect(lambda _checked=False, n=name: self._set_instance_filter(n))
        self._instance_chip_group.addButton(chip)
        self._instance_chips[name] = chip
        self._instance_chip_box.addWidget(chip)
        return chip

    def _set_instance_filter(self, name: str) -> None:
        """Фильтр по экземпляру: "" (все) либо имя экземпляра из ответа сервиса."""
        self._log_filters["instance"] = str(name or "")
        active = self._instance_chips.get(self._log_filters["instance"])
        active = active if active is not None else self._instance_chip_all
        for chip in self._instance_chips.values():
            checked = chip is active
            if chip.isChecked() != checked:
                chip.blockSignals(True)
                chip.setChecked(checked)
                chip.blockSignals(False)
            self._update_chip_style(chip)
        self._update_mode_toggle()
        self._rerender()
        self._scroll_log_to_bottom()

    def _update_instance_chips(self, names: Sequence[str], primary: str | None) -> None:
        """Собрать чипы экземпляров по именам из ответа сервиса (ряд показываем)."""
        key = tuple(str(n) for n in names)
        if key == self._instance_chip_names and primary == self._instance_chip_primary:
            self._frame_instance_filter.setVisible(True)
            return
        for stale in [n for n in self._instance_chips if n]:
            self._remove_instance_chip(stale)
        for name in key:
            label = instance_label(name, primary) or name
            self._make_instance_chip(name, label, f"Только строки экземпляра «{label}»")
        self._instance_chip_names = key
        self._instance_chip_primary = primary
        self._frame_instance_filter.setVisible(True)
        if self._log_filters["instance"] and self._log_filters["instance"] not in key:
            # Экземпляр исчез из конфига — возвращаемся к «все».
            self._set_instance_filter("")

    def _remove_instance_chip(self, name: str) -> None:
        chip = self._instance_chips.pop(name, None)
        if chip is None:
            return
        self._instance_chip_group.removeButton(chip)
        chip.setParent(None)
        chip.deleteLater()

    def _clear_instance_chips(self) -> None:
        """Фича выключена: ряд фильтра по экземплярам не нужен — прячем."""
        for name in [n for n in self._instance_chips if n]:
            self._remove_instance_chip(name)
        self._instance_chip_names = ()
        self._instance_chip_primary = None
        self._frame_instance_filter.setVisible(False)
        if self._log_filters["instance"]:
            self._log_filters["instance"] = ""
            chip = self._instance_chip_all
            chip.blockSignals(True)
            chip.setChecked(True)
            chip.blockSignals(False)
            self._update_chip_style(chip)

    def _line_instance(self, line: str) -> str:
        """Экземпляр строки лога: из префикса «[name] », иначе primary («общий»)."""
        name = instance_of_line(line, self._engine_instance_names)
        if name:
            return name
        return self._engine_primary_name or DEFAULT_PRIMARY_INSTANCE

    def _reset_all_filters(self) -> None:
        """«Сбросить» в колонке фильтров: все чипы, домен и режим → по умолчанию."""
        for chip in list(self._chip_map):
            if chip.isChecked():
                # Сигналы глушим: перерисовка будет одна, в конце
                chip.blockSignals(True)
                chip.setChecked(False)
                chip.blockSignals(False)
                self._update_chip_style(chip)
        self._log_filters["statuses"].clear()
        self._log_filters["protos"].clear()
        self._log_filters["procs"].clear()
        self._log_filters["locked"] = False
        self._log_filters["direct"] = False  # direct-строки снова скрыты
        self._log_filters["instance"] = ""
        for chip in self._instance_chips.values():
            chip.blockSignals(True)
            chip.setChecked(chip is self._instance_chip_all)
            chip.blockSignals(False)
            self._update_chip_style(chip)
        self._log_filters["mode"] = "any"
        self._btn_mode_any.setChecked(True)
        self._btn_mode_all.setChecked(False)
        self._edit_filter.blockSignals(True)
        self._edit_filter.clear()
        self._edit_filter.blockSignals(False)
        self._domain_filter = ""
        self._update_mode_toggle()
        self._rerender()

    # ---- Чипы процессов (docs/process-attribution.md §4) --------------------

    def _note_proc(self, proc: str) -> None:
        """Встретился новый процесс в логе → чип в строке фильтров (по алфавиту)."""
        if proc in self._proc_chips:
            return
        chip = QtWidgets.QPushButton(proc)
        chip.setObjectName("chipToggle")
        chip.setCheckable(True)
        chip.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Maximum, QtWidgets.QSizePolicy.Policy.Fixed
        )
        chip.setToolTip(f"Только строки процесса {proc}")
        chip.toggled.connect(lambda _checked, b=chip: self._on_chip_toggled(b))
        self._proc_chips[proc] = chip
        self._chip_map[chip] = ("proc", proc)
        self._update_chip_style(chip)
        while self._proc_box.count():
            self._proc_box.takeAt(0)  # виджеты живут в _proc_chips, не удаляем
        for name in sorted(self._proc_chips):
            self._proc_box.addWidget(self._proc_chips[name])

    def _reset_proc_chips(self) -> None:
        """Очистка лога: встреченных процессов больше нет — чипы и выбор сбрасываем."""
        self._log_filters["procs"].clear()
        while self._proc_box.count():
            item = self._proc_box.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is None:
                continue
            self._chip_map.pop(widget, None)
            widget.deleteLater()
        self._proc_chips.clear()

    def _set_mode(self, mode: str) -> None:
        """Тумблер any/all (веб: .seg-btn)."""
        self._log_filters["mode"] = "all" if mode == "all" else "any"
        self._rerender()
        self._scroll_log_to_bottom()

    # ---- Лог: буфер / рендер ------------------------------------------------

    def _clear_log(self) -> None:
        """Кнопка «Очистить»: буфер + рендер (веб: #btn-clear-log).

        Категория direct возвращается в состояние по умолчанию (скрыта):
        чип выключается вместе с очисткой лога.
        """
        self._full_lines = []
        self._line_procs = []
        self._reset_proc_chips()
        if self._log_filters["direct"]:
            self._log_filters["direct"] = False
            for chip, (kind, _value) in self._chip_map.items():
                if kind == "direct" and chip.isChecked():
                    chip.blockSignals(True)
                    chip.setChecked(False)
                    chip.blockSignals(False)
                    self._update_chip_style(chip)
            self._update_mode_toggle()
        self._rerender()

    def _make_line_item(self, line: str) -> QtWidgets.QTreeWidgetItem:
        """Одна строка лога: колонка 1 — «⚡», если это FAIL с хостом.

        Веб добавляет кнопку «⚡» прямой проверки (baseline) на ✗ FAIL-строки;
        здесь — клик по «⚡» (колонка 1) вызывает проверку (см. _on_tree_item_clicked).
        Сырой текст хранится в _ROLE_RAW, чтобы дописать расшифровку стратегии
        («strategy N») без потери исходной строки.
        """
        fail_host = host_from_fail_line(line)
        col1 = "⚡" if fail_host else ""
        # Колонка 2 — метка экземпляра ([engines]): у строк primary её нет
        # (они и есть «общий»), у остальных — подпись из префикса «[games] …».
        instance_name = instance_of_line(line, self._engine_instance_names)
        inst_col = instance_label(instance_name, self._engine_primary_name) if instance_name else ""
        item = QtWidgets.QTreeWidgetItem([line, col1, inst_col])
        item.setData(0, _ROLE_KIND, "line")
        item.setData(0, _ROLE_RAW, line)
        if inst_col:
            item.setToolTip(2, f"Экземпляр движка: {inst_col}")
        if fail_host:
            item.setData(0, _ROLE_HOST, fail_host)
            tip = f"Проверить напрямую (baseline): {fail_host}"
            item.setToolTip(0, tip)
            item.setToolTip(1, tip)
        # Расшифровка «strategy N» (из кэша сразу или приедет из call_service)
        self._annotate_strategy(item, line)
        return item

    # ---- Расшифровка номеров стратегий (фидбек живой машины) -----------------

    def _annotate_strategy(self, item: QtWidgets.QTreeWidgetItem, line: str) -> None:
        """Дописать к строке лога человекочитаемую расшифровку стратегии.

        Кэш по (askey, номер): строка с уже известным ключом аннотируется сразу;
        первый запрос уходит в call_service (чтение рабочей копии конфига — не
        из UI-треда), остальные строки того же ключа ждут в очереди и получают
        расшифровку по одному ответу (без N вызовов на поток лога).
        """
        ref = strategy_ref_from_line(line)
        if ref is None:
            return
        askey, strategy_no = ref
        key = (askey, strategy_no)
        if key in self._strategy_cache:
            info = self._strategy_cache[key]
            if info is not None:
                self._apply_strategy_annotation(item, info)
            return
        waiters = self._strategy_waiters.setdefault(key, [])
        waiters.append(item)
        if len(waiters) == 1:
            self._request_strategy_info(askey, strategy_no)

    def _request_strategy_info(self, askey: str, strategy_no: int) -> None:
        """Запрос расшифровки через call_service (путь берём у живого runner'а)."""

        def op() -> StrategyInfo | None:
            path: str | None = None
            try:
                svc = _service_factory()
                ensure = getattr(svc, "ensure_runner", None)
                runner = ensure() if callable(ensure) else None
                path = getattr(runner, "runtime_config_path", None) or None
            except Exception:  # noqa: BLE001 — без runner'а читаем путь по умолчанию
                path = None
            return describe_strategy_info(askey, strategy_no, path=path)

        key = (askey, strategy_no)

        def on_done(payload: Any) -> None:
            info = payload if isinstance(payload, StrategyInfo) else None
            self._strategy_cache[key] = info
            for item in self._strategy_waiters.pop(key, []):
                if info is not None:
                    self._apply_strategy_annotation(item, info)

        def on_error(_err: str) -> None:
            # Не смогли прочитать конфиг — негативный кэш, строки без расшифровки
            self._strategy_cache[key] = None
            self._strategy_waiters.pop(key, None)

        self._call_service(op, on_done, on_error)

    def _apply_strategy_annotation(
        self, item: QtWidgets.QTreeWidgetItem, info: StrategyInfo
    ) -> None:
        """Дописать к строке « — <краткая расшифровка>» и полную строку в тултип.

        Неоднозначный номер (движок логирует только номер, а в блоке он
        повторяется в разных circular/payload-группах) помечается «⚠×N» прямо
        в строке — не выдаём догадку за факт; расшифровка в тултипе.
        """
        raw = item.data(0, _ROLE_RAW)
        if not isinstance(raw, str):
            return
        suffix = info.brief
        if info.candidates > 1:
            suffix = f"{suffix} ⚠×{info.candidates}"
        try:
            item.setText(0, f"{raw}  —  {suffix}")
            item.setToolTip(0, info.tooltip)
            if not item.text(1):
                item.setToolTip(1, info.tooltip)
        except RuntimeError:
            # C++-объект уже удалён (rerender) — новые строки возьмут кэш заново
            return

    @staticmethod
    def _badges_text(protos: str, locked: str, counts: str) -> str:
        """Текст колонки-бейджей группы: прото-теги + «🔒 лок» + счётчики."""
        return " ".join(p for p in (protos, locked, counts) if p)

    @staticmethod
    def _locked_badge(counts: dict[str, Any]) -> str:
        """Бейдж замка группы: «🔒 лок ×N» или «🔒 лок» (веб: locked-tag)."""
        if counts["locked"]:
            return f"🔒 лок ×{counts['locked']}"
        return "🔒 лок" if counts["locked_marked"] else ""

    def _on_group_toggled(self, item: QtWidgets.QTreeWidgetItem) -> None:
        if item.data(0, _ROLE_KIND) != "group":
            return
        key = item.data(0, _ROLE_HOST).strip().lower()
        opened = item.isExpanded()
        if opened == (key in self._expanded_hosts):
            return  # восстановление после перерисовки, не действие пользователя
        if opened:
            self._expanded_hosts.add(key)
        else:
            self._expanded_hosts.discard(key)
        if self._expanded_hosts:
            self._log_settings.setValue(_EXPANDED_HOSTS_KEY, sorted(self._expanded_hosts))
        else:
            self._log_settings.remove(_EXPANDED_HOSTS_KEY)
        self._log_settings.sync()
        # Несмежные серии остаются отдельными группами, но выбор у хоста один.
        with QtCore.QSignalBlocker(self._tree):
            for index in range(self._tree.topLevelItemCount()):
                other = self._tree.topLevelItem(index)
                if other.data(0, _ROLE_KIND) == "group" and other.data(0, _ROLE_HOST).strip().lower() == key:
                    other.setExpanded(opened)

    def _make_group_item(self, host: str, lines: list[str]) -> QtWidgets.QTreeWidgetItem:
        """Заголовок группы: домен + бейджи (js: buildGroupEl). Дети — строки.

        Дети добавляются сразу (Qt держит тысячи_ITEMS без ленивости DOM),
        состояние раскрытия восстанавливаем после вставки в дерево.
        """
        st = group_stats(lines)
        protos = " ".join(f"[{p}]" for p in st["protos"])
        counts = {
            "ok": st["ok"],
            "fail": st["fail"],
            "locked": st["locked"],
            "locked_marked": st["locked_marked"],
        }
        item = QtWidgets.QTreeWidgetItem(
            [host, self._badges_text(protos, self._locked_badge(counts), f"✓{st['ok']} · ✗{st['fail']}")]
        )
        item.setData(0, _ROLE_KIND, "group")
        item.setData(0, _ROLE_HOST, host)
        item.setData(0, _ROLE_PROTOS, protos)  # для инкрементального обновления бейджей
        item.setToolTip(0, host)
        for line in lines:
            item.addChild(self._make_line_item(line))
        return item

    def _track_last_group(self, host: str, item: QtWidgets.QTreeWidgetItem, lines: list[str]) -> None:
        """js: trackLastGroup — последняя группа для инкрементального append."""
        st = group_stats(lines)
        self._last_group_ref = {
            "kind": "group",
            "host": host,
            "item": item,
            "protos": str(item.data(0, _ROLE_PROTOS) or ""),
            "counts": {
                "ok": st["ok"],
                "fail": st["fail"],
                "locked": st["locked"],
                # Ключ обязан совпадать с _locked_badge: тот читает
                # counts["locked_marked"] (был дрейф "marked" -> KeyError).
                "locked_marked": st["locked_marked"],
            },
        }

    def _track_last_single_line(self, host: str, item: QtWidgets.QTreeWidgetItem, line: str) -> None:
        """«Скрытая» группа из ОДНОЙ строки: пока рендерим plain line.

        Фидбек живой машины: одиночное соединение — обычная строка лога без
        групповой обёртки. Запоминаем её как кандидата lastGroupRef: если
        следующей строкой придёт тот же домен (консекутивность как в js),
        plain line инкрементально «промоутится» в стак (_promote_line_to_group).
        """
        self._last_group_ref = {"kind": "line", "host": host, "item": item, "line": line}

    def _promote_line_to_group(self, ref: dict[str, Any], second_line: str) -> None:
        """Вторая строка того же домена: plain line → стак (заголовок + дети).

        Инкрементально, БЕЗ полного ререндера: находим plain line в дереве
        и заменяем её группой на том же месте. Видимость не пересчитываем —
        обе строки уже прошли apply-фильтры на момент append (та же цепочка
        проверок, что и для обычного добавления), элемент существовал в дереве.
        """
        host = ref["host"]
        lines = [ref["line"], second_line]
        group_item = self._make_group_item(host, lines)
        tree = self._tree
        index = tree.indexOfTopLevelItem(ref["item"])
        tree.takeTopLevelItem(index)
        tree.insertTopLevelItem(index, group_item)
        group_item.setExpanded(host.strip().lower() in self._expanded_hosts)
        self._track_last_group(host, group_item, lines)

    def _update_group_badges(self, ref: dict[str, Any]) -> None:
        c = ref["counts"]
        ref["item"].setText(
            1,
            self._badges_text(ref["protos"], self._locked_badge(c), f"✓{c['ok']} · ✗{c['fail']}"),
        )

    def _add_empty_placeholder(self, text: str) -> None:
        item = QtWidgets.QTreeWidgetItem([text, ""])
        item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)  # не выделяется/не кликается
        font = item.font(0)
        font.setItalic(True)
        item.setFont(0, font)
        self._tree.addTopLevelItem(item)
        self._empty_item = item

    def _empty_state_text(self) -> str:
        """Текст пустого лога: пусто / под фильтр не попало / скрыты только direct."""
        if not self._full_lines:
            return "Лог обучения будет отображаться здесь…"
        if all(is_direct_line(line) for line in self._full_lines):
            return (
                "В логе только строки direct-проверок — включите чип «direct» справа, "
                "чтобы их увидеть"
            )
        return "Под фильтр не попало ни одной строки"

    def _maybe_update_empty_state(self) -> None:
        """Обновить текст плейсхолдера, не перерисовывая всё дерево."""
        if self._empty_item is None:
            return
        text = self._empty_state_text()
        try:
            if self._empty_item.text(0) != text:
                self._empty_item.setText(0, text)
        except RuntimeError:
            self._empty_item = None

    def _rerender(self) -> None:
        """Полная перерисовка видимого лога из буфера (js: rerender)."""
        self._tree.setUpdatesEnabled(False)
        self._tree.clear()
        self._empty_item = None
        self._last_group_ref = None
        shown = [
            line
            for index, line in enumerate(self._full_lines)
            if self._matches_filter(line, self._line_proc_at(index))
        ]
        if not shown:
            # Пустой прямоугольник вместо текста был непонятен: различаем
            # «лог пуст», «под фильтр не попало» и «скрыты только direct-строки»
            self._add_empty_placeholder(self._empty_state_text())
            self._tree.setUpdatesEnabled(True)
            self._update_counter()
            return
        groups = build_groups(shown)
        last_item: QtWidgets.QTreeWidgetItem | None = None
        last_item_is_single_group = False
        for group in groups:
            if group["host"] is None:
                for line in group["lines"]:
                    item = self._make_line_item(line)
                    self._tree.addTopLevelItem(item)
                    last_item = item
                    last_item_is_single_group = False
                continue
            if len(group["lines"]) == 1:
                # Фидбек живой машины: одиночное соединение — ОБЫЧНАЯ строка
                # лога, без групповой обёртки (бейджи одиночке не нужны)
                item = self._make_line_item(group["lines"][0])
                self._tree.addTopLevelItem(item)
                last_item = item
                last_item_is_single_group = True
                continue
            item = self._make_group_item(group["host"], group["lines"])
            self._tree.addTopLevelItem(item)
            item.setExpanded(group["host"].strip().lower() in self._expanded_hosts)
            last_item = item
            last_item_is_single_group = False
        # Инкрементальный append продолжает последнюю группу: настоящую (2+
        # строки) — как группу, одиночную — как кандидата на промоушен
        last_group = groups[-1]
        if last_group["host"] is not None and last_item is not None:
            if last_item_is_single_group and len(last_group["lines"]) == 1:
                self._track_last_single_line(last_group["host"], last_item, last_group["lines"][0])
            elif last_item.data(0, _ROLE_KIND) == "group":
                self._track_last_group(last_group["host"], last_item, last_group["lines"])
        self._tree.setUpdatesEnabled(True)
        self._update_counter()

    def _append_line(self, line: str, proc: str | None = None) -> None:
        """Дописать строку в буфер и (если прошла фильтр) в дерево (js: appendLine).

        ``proc`` — процесс-инициатор строки (docs/process-attribution.md §4): он
        ложится в параллельный _line_procs и пополняет чипы процессов. Локальные
        строки страницы (INFO) процесса не имеют — None.
        """
        self._full_lines.append(line)
        self._line_procs.append(proc)
        if proc:
            self._note_proc(proc)
        if len(self._full_lines) > MAX_LINES:
            # Кольцевой буфер: хвост MAX_LINES + полная перерисовка
            self._full_lines = self._full_lines[-MAX_LINES:]
            self._line_procs = self._line_procs[-MAX_LINES:]
            self._rerender()
            self._scroll_log_to_bottom()
            return
        if not self._matches_filter(line, proc):
            # Строка скрыта фильтром — состояние пустого лога всё равно должно
            # быть честным (например, «под фильтр не попало…» вместо пустоты)
            self._maybe_update_empty_state()
            self._update_counter()
            return
        if self._empty_item is not None:
            self._tree.takeTopLevelItem(self._tree.indexOfTopLevelItem(self._empty_item))
            self._empty_item = None
        near_bottom = self._is_log_near_bottom()
        host = host_from_line(line)
        ref = self._last_group_ref
        same_key = host and ref and ref["host"].lower() == host.lower()
        if same_key and ref.get("kind") == "line":
            # Вторая строка того же домена: plain line → стак, инкрементально
            self._promote_line_to_group(ref, line)
        elif same_key:
            # Продолжение группы: ребёнок + обновление бейджей
            ref["item"].addChild(self._make_line_item(line))
            c = ref["counts"]
            if "✓" in line:
                c["ok"] += 1
            if "✗" in line:
                c["fail"] += 1
            m = RE_LOCK_X.search(line)
            if m:
                c["locked"] += int(m.group(1))
            elif "· лок" in line:
                c["locked_marked"] = True
            # Heartbeat-лок «🔁 лок: host = strategy N ×M» — тот же счётчик бейджа
            hb = RE_HEARTBEAT.search(line)
            if hb:
                if hb.group(2):
                    c["locked"] += int(hb.group(2))
                else:
                    c["locked_marked"] = True
            self._update_group_badges(ref)
        elif host:
            # Одиночное соединение: plain line без групповой обёртки (фидбек).
            # Осторожный кандидат lastGroupRef — вторая строка того же домена
            # превратит её в стак.
            item = self._make_line_item(line)
            self._tree.addTopLevelItem(item)
            self._track_last_single_line(host, item, line)
        else:
            # INFO/raw-строка закрывает группу
            self._tree.addTopLevelItem(self._make_line_item(line))
            self._last_group_ref = None
        if near_bottom:
            self._scroll_log_to_bottom()
        self._update_counter()

    def _update_counter(self) -> None:
        """Счётчик «показано N из M» + текст текущего фильтра рядом с логом."""
        total = len(self._full_lines)
        shown = sum(
            1
            for index, line in enumerate(self._full_lines)
            if self._matches_filter(line, self._line_proc_at(index))
        )
        if shown == total and not self._has_active_filters():
            self._lbl_counter.setText(f"{total} строк" if total else "")
        else:
            self._lbl_counter.setText(f"Показано {shown} из {total}")
        self._lbl_filter_state.setText(self._filter_state_text())

    def _has_active_filters(self) -> bool:
        """Есть ли активный фильтр (включая скрытие direct-строк по умолчанию)."""
        return bool(
            self._domain_filter
            or self._log_filters["statuses"]
            or self._log_filters["protos"]
            or self._log_filters["procs"]
            or self._log_filters["locked"]
            or self._log_filters["direct"]
            or self._log_filters["instance"]
        )

    def _filter_state_text(self) -> str:
        """Человекочитаемое состояние фильтров: категории, домен, режим, direct."""
        parts: list[str] = []
        statuses = self._log_filters["statuses"]
        if "success" in statuses:
            parts.append("успех")
        if "fail" in statuses:
            parts.append("провал")
        if self._log_filters["locked"]:
            parts.append("лок")
        proto_names = {"tls": "TLS", "http": "HTTP", "other": "UDP/др."}
        protos = self._log_filters["protos"]
        if protos:
            parts.append("протокол: " + ", ".join(proto_names.get(p, p) for p in sorted(protos)))
        procs = self._log_filters["procs"]
        if procs:
            parts.append("процессы: " + ", ".join(sorted(procs)))
        instance = self._log_filters["instance"]
        if instance:
            parts.append(
                "экземпляр: " + (instance_label(instance, self._engine_primary_name) or instance)
            )
        if self._domain_filter:
            parts.append(f"домен: {self._domain_filter}")
        mode_text = "любой" if self._log_filters["mode"] == "any" else "все"
        if parts:
            text = f"фильтр: {', '.join(parts)} · режим: {mode_text}"
        else:
            text = "фильтры не заданы"
        direct = bool(self._log_filters["direct"])
        return text + (" · direct: показан" if direct else " · direct: скрыт")

    def _is_log_near_bottom(self) -> bool:
        """«Был у нижнего края» — автоскролл только если пользователь не листал (js: <60px)."""
        bar = self._tree.verticalScrollBar()
        return bar.maximum() - bar.value() < 60

    def _scroll_log_to_bottom(self) -> None:
        bar = self._tree.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _on_tree_item_clicked(self, item: QtWidgets.QTreeWidgetItem, column: int) -> None:
        """Клик по «⚡» в колонке 1 FAIL-строки → прямая проверка (baseline).

        Веб: делегированный клик по .btn-direct-check.
        """
        if column != 1:
            return
        host = item.data(0, _ROLE_HOST)
        if host:
            self._direct_check_host(str(host))

    # ---- Статус / фазы (js: applyPhase / applyEngineStatus) ------------------

    def _apply_phase(self) -> None:
        """Карточка фазы: иконка + текст + активный пункт легенды."""
        ico, text = PHASES.get(self._phase, PHASES["idle"])
        self._lbl_diag_ico.setText(ico)
        self._lbl_diag_text.setText(text)
        self._frame_diagnosis.setProperty("phaseState", self._phase)
        self._refresh_style(self._frame_diagnosis)
        for lbl, state in self._legend_items:
            active = state == self._phase
            lbl.setProperty("legendActive", active)
            font = lbl.font()
            font.setBold(active)
            lbl.setFont(font)
            self._refresh_style(lbl)

    def _apply_engine_status(self) -> None:
        """Пилюля статуса + кнопка движка + лог-ID/PID (js: applyEngineStatus)."""
        st = self._status or {}
        running = bool(st.get("running"))
        phase = st.get("phase") or ("running" if running else "stopped")

        if phase == "starting":
            pill_text, pill_state = "● Запуск…", "transient"
        elif phase == "stopping":
            pill_text, pill_state = "● Остановка…", "transient"
        elif running:
            pill_text, pill_state = "● Запущен", "running"
        else:
            pill_text, pill_state = "● Остановлен", "stopped"
        self._lbl_pill.setText(pill_text)
        self._lbl_pill.setProperty("pillState", pill_state)
        self._refresh_style(self._lbl_pill)

        # Кнопка движка: действие (запуск/остановка) — векторной иконкой,
        # текст без эмодзи-глифов (на живой машине они рендерились пиксельно).
        label = (
            "Запуск…"
            if phase == "starting"
            else "Остановка…"
            if phase == "stopping"
            else "Остановка"
            if running
            else "Запуск"
        )
        self._btn_engine_toggle.setText(label)
        self._btn_engine_toggle.setIcon(
            self._vector_icon("stop" if running and phase != "stopping" else "play")
        )
        self._btn_engine_toggle.setEnabled(phase not in ("starting", "stopping"))
        self._btn_engine_toggle.setProperty("stopMode", bool(running and phase != "stopping"))
        self._refresh_style(self._btn_engine_toggle)

        meta: list[str] = []
        if st.get("log_id"):
            meta.append(f"Лог: {st['log_id']}")
        if st.get("pid"):
            meta.append(f"PID: {st['pid']}")
        self._lbl_meta.setText(" · ".join(meta))

    def _show_status_message(self, message: str, kind: str = "info") -> None:
        """Инлайн-зона статуса — аналог тостов: успех/ошибка/инфо."""
        prefix = "✅ " if kind == "success" else "⚠ " if kind == "error" else "ℹ "
        self._lbl_status.setText(prefix + str(message))
        self._lbl_status.setProperty("statusKind", kind)
        self._refresh_style(self._lbl_status)

    @staticmethod
    def _refresh_style(widget: QtWidgets.QWidget) -> None:
        """Переприменить QSS после смены динамического свойства."""
        style = widget.style()
        style.unpolish(widget)
        style.polish(widget)

    # ---- Команды (js: toggleEngine / relearn / directCheckHost) ---------------

    def _toggle_engine(self) -> None:
        """Кнопка «Запуск/Остановка» (js: toggleEngine).

        Свежий статус перед ветвлением (сигнал мог умереть — иначе клик шлёт
        stop вместо start); ошибка чтения — решаем по последнему известному.
        """
        self._btn_engine_toggle.setEnabled(False)

        def on_status(payload: Any) -> None:
            st = (
                payload.get("data")
                if isinstance(payload, dict) and isinstance(payload.get("data"), dict)
                else payload
            )
            if isinstance(st, dict) and st:
                self._status = st
            self._engine_branch()

        def on_status_error(_err: str) -> None:
            # API недоступен — решаем по последнему известному статусу (как в js:
            # ошибка чтения глотается молча, без тоста)
            self._engine_branch()

        self._call_service(lambda: _service_factory().status(), on_status, on_status_error)

    def _engine_branch(self) -> None:
        running = bool((self._status or {}).get("running"))
        message = "Оркестратор остановлен" if running else "Оркестратор запущен"

        def on_done(_payload: Any) -> None:
            self._show_status_message(message, "success")
            self._btn_engine_toggle.setEnabled(True)

        def on_error(err: str) -> None:
            self._show_status_message(err, "error")
            # Разблокировка всегда: кнопка не должна залипать disabled (P-фикс js)
            self._btn_engine_toggle.setEnabled(True)

        op = (lambda: _service_factory().engine_stop()) if running else (lambda: _service_factory().engine_start())
        self._call_service(op, on_done, on_error)

    def _relearn(self) -> None:
        """«Сбросить обучение»: confirm + svc.learned_reset (js: relearn)."""
        if not self._btn_relearn.isEnabled():
            return
        self._btn_relearn.setEnabled(False)
        order = _confirm_reset(self)
        if order is None:
            self._btn_relearn.setEnabled(True)
            return

        def on_done(_payload: Any) -> None:
            message = "Обучение сброшено"
            if order == "recalculate":
                if _payload.get("order_recalculated"):
                    message += ". Порядок стратегий пересчитан"
                else:
                    message += ". Недостаточно данных, порядок стратегий сохранён"
            self._show_status_message(message, "success")
            self._append_line(f"[INFO] {message} (по команде из UI)")
            self._btn_relearn.setEnabled(True)

        def on_error(err: str) -> None:
            self._show_status_message(err, "error")
            self._btn_relearn.setEnabled(True)

        self._call_service(lambda: _service_factory().learned_reset(order=order), on_done, on_error)

    def _direct_check_host(self, host: str) -> None:
        """Прямая baseline-проверка цели с FAIL-строки (js: directCheckHost).

        ok → «direct работает — цель переведена на прямой проход»;
        fail → «direct не работает: detail». Затем лог/статус и чип direct-ok.
        """
        host = str(host or "").strip()
        if not host or host in self._checking_hosts:
            return
        self._checking_hosts.add(host)

        def finish() -> None:
            self._checking_hosts.discard(host)
            self._apply_engine_status()
            self._apply_phase()
            self._schedule_direct_ok_reload()

        def on_done(payload: Any) -> None:
            result = probe_result_of(payload)
            ok = bool(result and result.get("ok"))
            detail = str((result or {}).get("detail") or "")
            rtt = (result or {}).get("rtt_ms") if result else None
            rtt_text = f", rtt {rtt} мс" if rtt is not None else ""
            if ok:
                self._show_status_message(
                    f"direct работает — цель переведена на прямой проход ({host})",
                    "success",
                )
            else:
                msg = f"direct не работает ({host})"
                self._show_status_message(f"{msg}: {detail}" if detail else msg, "error")
            info = (
                f"[INFO] ⚡ direct-проверка {host} (baseline): "
                f"{'OK' if ok else 'FAIL'}{rtt_text}"
                + (f" — {detail}" if detail else "")
            )
            self._append_line(info)
            finish()

        def on_error(err: str) -> None:
            # Ручки может не быть или API-ошибка — показываем, UI не падает
            self._show_status_message(err, "error")
            finish()

        self._call_service(
            lambda: _service_factory().probes_check(host, "baseline"), on_done, on_error
        )

    def _reload_direct_ok(self) -> None:
        """Чип «⚡ direct-ok: N» из svc.probes_status (js: reloadDirectOk).

        direct_ok_count — число целей, где прямой проход работает; нет поля —
        чип скрыт.
        """
        def on_done(payload: Any) -> None:
            data = (
                payload.get("data")
                if isinstance(payload, dict) and isinstance(payload.get("data"), dict)
                else payload
            )
            n = data.get("direct_ok_count") if isinstance(data, dict) else None
            if isinstance(n, (int, float)):
                self._lbl_direct_ok.setText(f"⚡ direct-ok: {n}")
                self._lbl_direct_ok.setVisible(True)
            else:
                self._lbl_direct_ok.setVisible(False)

        def on_error(_err: str) -> None:
            self._lbl_direct_ok.setVisible(False)

        self._call_service(lambda: _service_factory().probes_status(), on_done, on_error)

    # ---- Экземпляры движка: данные, действия, ленивая загрузка ---------------

    def showEvent(self, event: "QtGui.QShowEvent") -> None:  # noqa: N802 (Qt-имя)
        """Первый показ страницы: подтянуть статус экземпляров (/api/engines).

        Новых потоков/опросов не заводим: блок экземпляров обновляется по этому
        событию и по bridge.status (ключ ``engines`` в /api/status).
        """
        super().showEvent(event)
        self._sync_pass_first()
        if not self._engines_loaded_once:
            self._engines_loaded_once = True
            self._reload_engines()

    def _reload_engines(self) -> None:
        """GET /api/engines → svc.engines_status() — только через call_service."""
        self._call_service(
            lambda: _service_factory().engines_status(),
            self._on_engines_loaded,
            self._on_engines_error,
        )

    @staticmethod
    def _payload_data(payload: Any) -> Any:
        """Развернуть обёртку {data: …}, если клиент её прислал."""
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            return payload.get("data")
        return payload

    def _on_engines_loaded(self, payload: Any) -> None:
        self._apply_engines_payload(self._payload_data(payload))

    def _on_engines_error(self, message: str) -> None:
        if is_engines_disabled_error(message):
            self._show_engines_disabled()
            return
        self._show_engines_disabled("Статус недоступен", retry=True)
        self._show_status_message(str(message), "error")

    def _show_engines_disabled(self, reason: str = "Один общий движок", *, retry: bool = False) -> None:
        """Отключаем только games: в этом режиме неизвестны отдельные экземпляры."""
        self._engines_sig = None
        self._engine_last_instances = {}
        self._engine_instance_names = []
        self._engine_primary_name = None
        self._clear_engine_rows()
        self._add_unavailable_games(reason, retry=retry)
        self._clear_instance_chips()

    def _clear_engine_rows(self) -> None:
        """Убрать строки-экземпляры (удаление отложенное — безопасно из слота).

        setParent(None) обязателен: иначе виджеты остаются детьми до обработки
        deleteLater и findChild находит уже снятые со страницы строки.
        """
        while self._engines_rows_box.count():
            item = self._engines_rows_box.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is None:
                continue
            widget.setParent(None)
            widget.deleteLater()
        self._engine_rows = {}

    def _apply_engines_payload(self, data: Any) -> None:
        """Различаем выключенный режим и недоступный статус."""
        if isinstance(data, dict) and data.get("enabled") is False:
            self._show_engines_disabled()
            return
        instances = data.get("instances") if isinstance(data, dict) else None
        if not isinstance(instances, dict) or not instances:
            self._show_engines_disabled("Статус недоступен", retry=True)
            return
        primary = str(data.get("primary") or DEFAULT_PRIMARY_INSTANCE)
        self._engine_primary_name = primary
        names = ordered_instance_names(list(instances), primary)
        self._engine_instance_names = names
        self._engine_last_instances = {
            str(name): dict(value) if isinstance(value, dict) else {}
            for name, value in instances.items()
        }
        self._update_instance_chips(names, primary)
        signature = (primary, self._engines_signature(self._engine_last_instances))
        if signature == self._engines_sig:
            return  # ничего не изменилось — виджеты не пересобираем
        self._engines_sig = signature
        self._render_engine_rows(self._engine_last_instances, primary)

    @staticmethod
    def _engines_signature(instances: dict[str, Any]) -> tuple[Any, ...]:
        """Подпись состояния строк: меняется — пересобираем, нет — не трогаем."""
        rows = []
        for name, engine in instances.items():
            data = engine if isinstance(engine, dict) else {}
            rows.append(
                (
                    str(name),
                    data.get("enabled"),
                    bool(data.get("running")),
                    data.get("pid"),
                    str(data.get("last_error") or ""),
                )
            )
        return tuple(rows)

    def _render_engine_rows(self, instances: dict[str, Any], primary: str | None) -> None:
        """Игровой фильтр всегда первый; после него прочие не-primary экземпляры."""
        self._clear_engine_rows()
        games = instances.get("games")
        if "games" not in instances or primary == "games":
            self._add_unavailable_games("Нет отдельного игрового движка")
        elif not isinstance(games, dict) or not isinstance(games.get("enabled"), bool):
            self._add_unavailable_games("Статус недоступен", retry=True)
        else:
            self._engines_rows_box.addWidget(self._make_engine_row("games", games, primary))
        for name in ordered_instance_names(list(instances), primary):
            if name == "games":
                continue
            row = self._make_engine_row(str(name), instances.get(name), primary)
            if row is not None:
                self._engines_rows_box.addWidget(row)

    def _apply_engine_instance_result(self, name: str, payload: Any) -> None:
        """Ответ per-instance ручки {ok, engine} → обновить строку без лишних запросов."""
        data = self._payload_data(payload)
        engine = data.get("engine") if isinstance(data, dict) else None
        if not isinstance(engine, dict) or not engine:
            self._reload_engines()
            return
        instances = {key: dict(value) for key, value in self._engine_last_instances.items()}
        entry = {key: value for key, value in engine.items() if key != "name"}
        instances[name] = entry
        self._engine_last_instances = instances
        self._engines_sig = None  # форсим пересборку строк под новый срез
        self._apply_engines_payload(
            {"enabled": True, "primary": self._engine_primary_name, "instances": instances}
        )

    def _engine_instance_toggle(self, name: str, enabled: bool) -> None:
        """Тумблер «включён» → POST /api/engines/{name}/enable {"enabled": bool}."""
        title = instance_label(name, self._engine_primary_name) or name
        state_text = "включён" if enabled else "выключен"

        def on_done(payload: Any) -> None:
            self._apply_engine_instance_result(name, payload)
            # Тумблер персистится в config.toml — честно подписываем.
            self._show_status_message(
                f"Экземпляр «{title}» {state_text} — сохранено в config.toml",
                "success",
            )

        def on_error(message: str) -> None:
            self._show_status_message(str(message), "error")
            self._reload_engines()

        self._call_service(
            lambda: _service_factory().engine_instance_set_enabled(name, bool(enabled)),
            on_done,
            on_error,
        )


def create_page(bridge: Any, call_service: Callable[..., None]) -> QtWidgets.QWidget:
    """Точка входа страницы (контракт реестра orch.qtui.pages)."""
    return OrchestratorPage(bridge, call_service)
