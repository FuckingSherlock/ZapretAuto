"""Страница «Процессы» Qt-GUI — перенос веб-страницы js/pages/processes.js 1:1.

Правила исключения трафика выбранных процессов из движка (process-rules).
Ручки бэкенда: GET/PUT /api/process-rules, POST add|remove|toggle|run,
GET /api/process-rules/status. Автообновление — каждые 5 с, только пока
страница видима (веб: setInterval + скрытая секция).

Карта соответствия веб → Qt:

- ``#pr-status`` + kv-строки                 → ``_diag_label`` + ``_st_*`` метки
- ``#pr-rules-body`` (таблица правил)        → ``_rules_table`` + ``_rule_rows``
- ``#pr-new-name/-pattern/-enabled``/``#pr-add`` → ``_new_name`` / ``_new_pattern`` / ``_new_enabled`` / кнопка
- ``#pr-enabled`` / ``#pr-interval`` / ``#pr-save`` / ``#pr-run`` → секция enabled/interval + кнопки
- ``#pr-matched-body``                       → ``_matched_table``
- ``#pr-ip-list`` (chip'ы IP)                → ``_ip_flow`` (_FlowLayout с QLabel-chip'ами)
- loading-note страницы                      → ``_loading_label``

Вторая половина страницы — per-process политика (контракт
``docs/process-attribution.md`` §4–§5, веб-аналога нет): таблица наблюдаемых
процессов и селектор политики в каждой строке.

- ``GET /api/processes/observed``  → ``_policy_table`` (процесс/pid/соединений/политика)
- ``GET /api/process-policies``    → исходные ``policies`` + флаг ``enabled``
- ``PUT /api/process-policies``    → ``_apply_policies`` (все правила целиком)

Имена svc-методов §5 выбирает владелец ``orch.service``; страница находит их
по списку приоритетных имён (``_OBSERVED_METHODS``/``_POLICIES_*_METHODS``), а
если бэкенда ещё нет — секция живёт в режиме «только чтение» с пояснением,
не ломая остальную страницу.

Особенности переноса:

- «Сохранить» собирает rules из таблицы (имя/pattern из строки, enabled из
  чекбокса строки) — как collectRulesFromDom() в вебе;
- regex-паттерны на клиенте НЕ валидируем (Python/PCRE-стиль «(?i)…»),
  валидирует бэкенд;
- renderRules не затирает поля, которые пользователь редактирует (фокус),
  как проверка document.activeElement в вебе;
- ВСЕ обращения к сервису — только через call_service; тосты → инлайн-зона
  статуса; деструктивное удаление — QMessageBox.question (через _confirm).

Цвета не хардкодим (dynamic-свойства state/kind для theme.qss), моноширинные
ячейки — QFont("Consolas") явно.
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Callable

from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
    QWidgetItem,
)

from orch.infra.logger import log
from orch.service.commands import get_service

# Интервал автообновления страницы, мс (пока страница видима) — как в вебе.
REFRESH_MS = 5000
# Сколько IP из excluded_ip_list показываем chip'ами.
MAX_IP_CHIPS = 50

# ---- per-process политика (docs/process-attribution.md §3–§5) ----------------
# Значения политики в API/конфиге: «auto» | «pass» | «strategy:<N>».
POLICY_AUTO = "auto"
POLICY_PASS = "pass"
POLICY_STRATEGY_KIND = "strategy"
POLICY_STRATEGY_PREFIX = "strategy:"
# Пункты селектора политики: (значение для API-вида, подпись в комбо).
POLICY_AUTO_TITLE = "авто"
POLICY_PASS_TITLE = "не трогать (pass)"
POLICY_STRATEGY_TITLE = "стратегия N…"
POLICY_KINDS: tuple[tuple[str, str], ...] = (
    (POLICY_AUTO, POLICY_AUTO_TITLE),
    (POLICY_PASS, POLICY_PASS_TITLE),
    (POLICY_STRATEGY_KIND, POLICY_STRATEGY_TITLE),
)
# Диапазон номера стратегии. Каталог стратегий (GET /api/strategies/catalog) не
# отдаёт номера circular-конфига, поэтому номер вводим числом с валидацией;
# диапазон совпадает с валидацией бэкенда (_norm_strategy: >= 1).
STRATEGY_MIN = 1
STRATEGY_MAX = 999
DEFAULT_STRATEGY_NO = 1
# Debounce отправки PUT: шаг спина 1→5 не должен давать пять рестартов движка.
POLICY_APPLY_DEBOUNCE_MS = 600
EMPTY_OBSERVED_NOTE = (
    "Процессов пока не видели — нужен патченный движок (pid в dpi desync-строках). "
    "Пока событий с pid нет, список пуст, а политика ни на что не влияет."
)
UNSUPPORTED_POLICY_NOTE = (
    "Сервис не отдаёт /api/processes/observed и /api/process-policies (эндпоинты "
    "docs/process-attribution.md §5 ещё не в бэкенде) — секция только для чтения."
)
# Имена svc-методов контракта §5. Канонические — первыми: владелец orch.service
# выбирает их сам, поэтому страница принимает несколько равнозначных имён.
_OBSERVED_METHODS: tuple[str, ...] = ("processes_observed", "process_observed_list", "observed_processes")
_POLICIES_GET_METHODS: tuple[str, ...] = (
    "process_policies_get",
    "process_policies_list",
    "process_policies",
)
_POLICIES_SAVE_METHODS: tuple[str, ...] = (
    "process_policies_save",
    "process_policies_set",
    "process_policies_update",
)

_MONO = "Consolas"
# Сентинел «ответ секции ещё не пришёл» (None — валидный пустой ответ).
_UNSET: Any = object()


def _mono_font(point_size: int = 9) -> QFont:
    """Монолитный шрифт для моно-ячеек/полей (контракт: задавать явно)."""
    font = QFont(_MONO)
    font.setPointSize(point_size)
    return font


def _num(value: Any) -> float | None:
    """JS Number(): не-число/NaN → None."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _fmt_ts_full(ts: Any) -> str:
    """epoch (сек или мс) → DD.MM HH:MM:SS; пусто/ноль → «—»."""
    n = _num(ts)
    if n is None or n <= 0:
        return "—"
    if n > 1e12:  # мс → с
        n = n / 1000.0
    return datetime.fromtimestamp(n).strftime("%d.%m %H:%M:%S")


def _fmt_bool(v: Any) -> str:
    """boolean → «да»/«нет»."""
    return "да" if v else "нет"


def coerce_strategy_no(value: Any) -> int:
    """Номер стратегии из строки/числа: целое в [STRATEGY_MIN, STRATEGY_MAX].

    Иначе ``ValueError`` с русским сообщением (текст уходит в зону статуса).
    """
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"Номер стратегии должен быть целым числом: {value!r}") from None
    if not STRATEGY_MIN <= number <= STRATEGY_MAX:
        raise ValueError(f"Номер стратегии вне диапазона {STRATEGY_MIN}…{STRATEGY_MAX}: {number}")
    return number


def parse_policy_spec(spec: Any) -> tuple[str, int | None]:
    """Значение политики API → (вид для UI, номер стратегии | None).

    «auto»/«pass»/«strategy:N» из контракта §3. Неизвестное или битое значение
    (старый бэкенд, мусор в конфиге) трактуем как «auto»: это безопасный дефолт
    «штатное обучение», и селектор всегда показывает валидное состояние.
    """
    text = str(spec or "").strip().lower()
    if text == POLICY_PASS:
        return POLICY_PASS, None
    if text.startswith(POLICY_STRATEGY_PREFIX):
        try:
            return POLICY_STRATEGY_KIND, coerce_strategy_no(text[len(POLICY_STRATEGY_PREFIX):])
        except ValueError:
            return POLICY_AUTO, None
    return POLICY_AUTO, None


def format_policy_spec(kind: Any, number: Any = None) -> str:
    """(вид селектора, номер) → значение политики для API («auto»|«pass»|«strategy:N»)."""
    if str(kind or "") == POLICY_PASS:
        return POLICY_PASS
    if str(kind or "") == POLICY_STRATEGY_KIND:
        return f"{POLICY_STRATEGY_PREFIX}{coerce_strategy_no(number)}"
    return POLICY_AUTO


def policy_label(spec: Any) -> str:
    """Подпись политики для tooltip/статуса: «авто» | «не трогать (pass)» | «стратегия 12»."""
    kind, number = parse_policy_spec(spec)
    if kind == POLICY_PASS:
        return POLICY_PASS_TITLE
    if kind == POLICY_STRATEGY_KIND:
        return f"стратегия {number}"
    return POLICY_AUTO_TITLE


def _fmt_last_seen(value: Any) -> str:
    """last_seen из хранилища (epoch-сек/мс или ISO-строка) → человекочитаемо."""
    n = _num(value)
    if n is not None and n > 0:
        return _fmt_ts_full(n)
    text = str(value or "").strip()
    return text.replace("T", " ")[:19] if text else "—"


def _svc_method(svc: Any, names: tuple[str, ...]) -> Callable[..., Any] | None:
    """Первый существующий метод сервиса из names (None — бэкенд §5 ещё не собран)."""
    for name in names:
        method = getattr(svc, name, None)
        if callable(method):
            return method
    return None


def _data_of(payload: Any) -> Any:
    """dataOf(): ответ может быть обёрнут {ok, data} — достаём data."""
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def _confirm(parent: QWidget | None, title: str, text: str, ok_label: str) -> bool:
    """confirmModal(): деструктивное удаление правила — QMessageBox.question.

    Функция уровня модуля — тесты подменяют ответ детерминированно.
    """
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    ok_btn = box.addButton(ok_label, QMessageBox.ButtonRole.YesRole)
    box.addButton("Отмена", QMessageBox.ButtonRole.NoRole)
    box.setIcon(QMessageBox.Icon.Question)
    box.exec()
    return box.clickedButton() is ok_btn


class _FlowLayout(QLayout):
    """Раскладка chip'ов IP «в строку с переносом» (аналог ul.chip-list).

    Классическая flow-раскладка Qt (упрощённая): виджеты идут слева направо,
    переносятся на новую строку при нехватке ширины.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items: list[QWidgetItem] = []
        self._spacing = 6

    def addItem(self, item) -> None:  # noqa: N802 (Qt API)
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):  # noqa: N802
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int):  # noqa: N802
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self) -> Qt.Orientations:  # noqa: N802
        return Qt.Orientations(Qt.Orientation(0))

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:  # noqa: N802
        return self.minimumSize()

    def minimumSize(self) -> QSize:  # noqa: N802
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        size += QSize(margins.left() + margins.right(), margins.top() + margins.bottom())
        return size

    def _do_layout(self, rect: QRect, test_only: bool) -> int:
        margins = self.contentsMargins()
        x = rect.x() + margins.left()
        y = rect.y() + margins.top()
        line_height = 0
        right = rect.right() - margins.right()
        for item in self._items:
            hint = item.sizeHint()
            next_x = x + hint.width() + self._spacing
            if next_x - self._spacing > right and line_height > 0:
                x = rect.x() + margins.left()
                y = y + line_height + self._spacing
                next_x = x + hint.width() + self._spacing
                line_height = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x
            line_height = max(line_height, hint.height())
        return y + line_height + margins.bottom() - rect.y()


class ProcessesPage(QWidget):
    """Страница «Процессы»: статус резолвера, правила, исключённые endpoint'ы."""

    def __init__(self, bridge: Any, call_service: Callable[..., None]) -> None:
        super().__init__()
        self._bridge = bridge
        self._call_service = call_service
        # Последний cfg.enabled — фолбэк для renderStatus, если статус его не принёс
        # (в вебе: st.enabled !== undefined ? st.enabled : cfg.enabled).
        self._cfg_enabled: bool | None = None
        # Строки таблицы правил: [{name, pattern, checkbox}] — из них «Сохранить»
        # собирает rules, как collectRulesFromDom() из DOM в вебе.
        self._rule_rows: list[dict[str, Any]] = []
        # ---- секция «Политика по процессам» (контракт §4–§5) ------------------
        # Строки таблицы: [{name, combo, spin, widget}] — из них собирается PUT.
        self._policy_rows: list[dict[str, Any]] = []
        # Последние policies из GET: PUT отправляет ВСЕ правила, поэтому правила
        # процессов, которых сейчас нет среди наблюдаемых, не должны потеряться.
        self._policy_policies: dict[str, str] = {}
        # Подпись последнего рендера: если данные не изменились, таблицу не
        # пересобираем (иначе автообновление раз в 5 с сбрасывало бы селектор).
        self._policy_signature: list[tuple[str, Any, Any, str]] = []
        # Умеет ли бэкенд §5 (есть ли svc-методы) — иначе секция только для чтения.
        self._policy_supported = True
        self._pending_observed: Any = _UNSET
        self._pending_policies: Any = _UNSET
        # История тостов/ошибок: диагностика (не прореживаем) + проверки в тестах.
        self._status_history: list[tuple[str, str]] = []
        self._build_ui()
        # Автообновление каждые 5 с, только пока страница видима.
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(REFRESH_MS)
        self._refresh_timer.timeout.connect(self._auto_refresh_tick)
        self._refresh_timer.start()
        # Debounce применения политики: изменение селектора → один PUT.
        self._policy_apply_timer = QTimer(self)
        self._policy_apply_timer.setSingleShot(True)
        self._policy_apply_timer.setInterval(POLICY_APPLY_DEBOUNCE_MS)
        self._policy_apply_timer.timeout.connect(self._apply_policies)
        # Первый показ данных — сразу при создании (как router → reloadProcesses).
        self._load_all()

    # ==================== UI ====================

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        # Инлайн-зона статуса: тосты и ошибки (аналог toast-контейнера веба).
        self._status_label = QLabel("")
        self._status_label.setObjectName("status-zone")
        self._status_label.setWordWrap(True)
        self._status_label.setProperty("kind", "empty")
        root.addWidget(self._status_label)
        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(lambda: self._notify("", "empty", ttl_ms=0))
        # loading-note: setLoading(page-processes) в вебе.
        self._loading_label = QLabel("")
        self._loading_label.setObjectName("loading-note")
        self._loading_label.hide()
        root.addWidget(self._loading_label)

        # Страница длинная — скролл.
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(10)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(content)
        root.addWidget(scroll, 1)

        title = QLabel("Процессы")
        title.setObjectName("page-title")
        content_layout.addWidget(title)
        desc = QLabel(
            "Исключение трафика выбранных процессов (VPN/прокси/игры) из обработки движком: "
            "резолвер матчит процессы по regex-паттерну и складывает их endpoint'ы в файл исключений "
            "(--ipset-exclude), после чего отправляет движку hup-reload."
        )
        desc.setObjectName("page-desc")
        desc.setWordWrap(True)
        content_layout.addWidget(desc)

        # ---------- карточка «Статус» ----------
        card, card_l, right = self._make_card("Статус")
        reload_btn = QPushButton("↻")
        reload_btn.setToolTip("Обновить")
        reload_btn.setObjectName("btn-ghost")
        reload_btn.clicked.connect(self._load_all)
        self._reload_btn = reload_btn
        # Кнопка ↻ занимает правую метку карточки (.card-title-right в вебе).
        right.hide()
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(reload_btn)
        card_l.addLayout(row)
        content_layout.addWidget(card)

        self._diag_label = QLabel("⏸ —")
        self._diag_label.setObjectName("status-diagnosis")
        self._diag_label.setProperty("state", "idle")
        self._diag_label.setWordWrap(True)
        card_l.addWidget(self._diag_label)
        self._st_enabled = self._make_kv_row(card_l, "Включено (enabled):")
        self._st_running = self._make_kv_row(card_l, "Резолвер запущен (running):")
        self._st_last_tick = self._make_kv_row(card_l, "Последний тик (last_tick):", mono=True)
        self._st_excluded = self._make_kv_row(card_l, "Исключено IP (excluded_ips):")
        self._st_hups = self._make_kv_row(card_l, "HUP отправлено (hups_sent):")
        self._st_exclude_file = self._make_kv_row(card_l, "Файл исключений (exclude_file):", mono=True)

        # ---------- карточка «Правила процессов» ----------
        card, card_l, count = self._make_card("Правила процессов")
        content_layout.addWidget(card)
        self._rules_count = count
        self._rules_table = self._make_table(["Имя", "Pattern (regex по exe)", "Вкл", ""], "pr-rules-table")
        self._rules_table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Stretch
        )
        card_l.addWidget(self._rules_table)
        self._rules_empty = self._make_empty_note("Нет правил — добавьте первое ниже", card_l)

        # Форма добавления правила.
        add_row = QHBoxLayout()
        self._new_name = QLineEdit()
        self._new_name.setPlaceholderText("Имя (например: karing)")
        self._new_name.returnPressed.connect(self._on_add)
        add_row.addWidget(self._new_name)
        self._new_pattern = QLineEdit()
        self._new_pattern.setPlaceholderText("Regex, например: (?i)\\karing\\.exe$")
        self._new_pattern.setFont(_mono_font())
        self._new_pattern.returnPressed.connect(self._on_add)
        add_row.addWidget(self._new_pattern, 1)
        self._new_enabled = QCheckBox("вкл")
        self._new_enabled.setChecked(True)
        add_row.addWidget(self._new_enabled)
        self._add_btn = QPushButton("➕ Добавить")
        self._add_btn.setObjectName("btn-primary")
        self._add_btn.clicked.connect(self._on_add)
        add_row.addWidget(self._add_btn)
        card_l.addLayout(add_row)
        hint = QLabel(
            "Pattern — регулярное выражение по полному пути исполняемого файла процесса, "
            "например (?i)\\(karing|wireguard)\\.exe$."
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        card_l.addWidget(hint)

        # Секция enabled/interval.
        section_row = QHBoxLayout()
        self._enabled_cb = QCheckBox("Включить исключение процессов (enabled)")
        section_row.addWidget(self._enabled_cb)
        section_row.addStretch(1)
        section_row.addWidget(QLabel("Интервал резолва, сек (interval_sec):"))
        self._interval_spin = QSpinBox()
        self._interval_spin.setRange(1, 3600)
        self._interval_spin.setSingleStep(1)
        self._interval_spin.setObjectName("pr-interval")
        section_row.addWidget(self._interval_spin)
        card_l.addLayout(section_row)

        buttons_row = QHBoxLayout()
        self._save_btn = QPushButton("💾 Сохранить")
        self._save_btn.setObjectName("btn-primary")
        self._save_btn.clicked.connect(self._on_save)
        buttons_row.addWidget(self._save_btn)
        self._run_btn = QPushButton("▶ Пересчитать")
        self._run_btn.clicked.connect(self._on_run)
        buttons_row.addWidget(self._run_btn)
        buttons_row.addStretch(1)
        card_l.addLayout(buttons_row)
        hint = QLabel(
            "«Сохранить» отправляет PUT /api/process-rules со всеми правилами из таблицы выше. "
            "«▶ Пересчитать» — ручной цикл резолва (POST /api/process-rules/run): файл исключений "
            "перезаписывается и движку отправляется hup."
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        card_l.addWidget(hint)

        # ---------- карточка «Исключённые endpoint'ы» ----------
        card, card_l, count = self._make_card("Исключённые endpoint'ы")
        content_layout.addWidget(card)
        self._ip_count = count
        self._matched_table = self._make_table(["Правило", "PID'ы процессов (matched)"], "pr-matched-table")
        card_l.addWidget(self._matched_table)
        self._matched_empty = self._make_empty_note("Нет процессов, совпавших с правилами", card_l)
        # ul#pr-ip-list — chip'ы IP с переносом строк.
        self._ip_flow = _FlowLayout()
        card_l.addLayout(self._ip_flow)
        self._ip_empty = self._make_empty_note("Список исключённых IP пуст", card_l)
        mtime_row = QHBoxLayout()
        key = QLabel("Файл исключений изменён (exclude_file_mtime):")
        key.setObjectName("kv-key")
        mtime_row.addWidget(key)
        self._ip_mtime = QLabel("—")
        self._ip_mtime.setObjectName("pr-ip-mtime")
        self._ip_mtime.setFont(_mono_font())
        mtime_row.addWidget(self._ip_mtime)
        mtime_row.addStretch(1)
        card_l.addLayout(mtime_row)

        # ---------- карточка «Политика по процессам» (контракт §4–§5) ----------
        card, card_l, count = self._make_card("Политика по процессам")
        content_layout.addWidget(card)
        self._policy_count = count
        self._policy_state = self._make_kv_row(card_l, "Политика включена (process_rules.enabled):")
        self._policy_table = self._make_table(
            ["Процесс", "PID", "Соединений", "Политика"], "pp-policy-table"
        )
        card_l.addWidget(self._policy_table)
        self._policy_empty = self._make_empty_note(EMPTY_OBSERVED_NOTE, card_l)
        hint = QLabel(
            "Политика применяется внутри движка по pid пакета (WinDivert FLOW → 5-tuple → pid). "
            "Изменение селектора сразу уходит в PUT /api/process-policies: runtime-lua "
            "перегенерируется, а запущенный движок перезапускается — несколько секунд без "
            "обучения. Номер стратегии — из того же circular-конфига, что в логе («strategy=N»). "
            "Флаг enabled общий с чекбоксом процесса-исключения выше (process_rules.enabled)."
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        card_l.addWidget(hint)

        content_layout.addStretch(1)

    def _make_card(self, title: str) -> tuple[QFrame, QVBoxLayout, QLabel]:
        """div.card с .card-title (+ правая метка .card-title-right)."""
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)
        title_row = QHBoxLayout()
        label = QLabel(title)
        label.setObjectName("card-title")
        title_row.addWidget(label)
        title_row.addStretch(1)
        right = QLabel("")
        right.setObjectName("card-title-right")
        title_row.addWidget(right)
        layout.addLayout(title_row)
        return card, layout, right

    def _make_kv_row(self, parent_layout: QVBoxLayout, key_text: str, mono: bool = False) -> QLabel:
        """kv-row: серый ключ слева, значение справа."""
        row = QHBoxLayout()
        key = QLabel(key_text)
        key.setObjectName("kv-key")
        row.addWidget(key)
        value = QLabel("—")
        if mono:
            value.setFont(_mono_font())
        row.addWidget(value)
        row.addStretch(1)
        parent_layout.addLayout(row)
        return value

    def _make_table(self, headers: list[str], object_name: str) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setObjectName(object_name)
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().hide()
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        table.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(True)
        return table

    def _make_empty_note(self, text: str, parent_layout: QVBoxLayout) -> QLabel:
        note = QLabel(text)
        note.setObjectName("empty-note")
        note.hide()
        parent_layout.addWidget(note)
        return note

    # ==================== уведомления ====================

    def _notify(self, text: str, kind: str = "info", ttl_ms: int = 5000) -> None:
        """Тост веба → инлайн-зона статуса. kind: info|success|error|empty."""
        self._status_history.append((kind, text))
        log(f"тост[{kind}]: {text}", "INFO", component="qtui.processes")
        self._status_label.setText(text)
        self._status_label.setProperty("kind", kind)
        self._status_label.style().unpolish(self._status_label)
        self._status_label.style().polish(self._status_label)
        if ttl_ms > 0:
            self._status_timer.start(ttl_ms)
        else:
            self._status_timer.stop()

    def _notify_error(self, message: str) -> None:
        """toastError(): в зону статуса — сообщение исключения, в лог — целиком.

        on_error приходит со строкой с traceback: последняя непустая строка —
        это «ExceptionType: message», аналог err.message в вебе.
        """
        log(f"ошибка API: {message}", "ERROR", component="qtui.processes")
        lines = [line for line in (message or "").strip().splitlines() if line.strip()]
        short = lines[-1][:300] if lines else "Неизвестная ошибка"
        self._notify(short, "error")

    def last_status(self) -> tuple[str, str] | None:
        """Последний показанный тост (kind, text) — для тестов и диагностики."""
        return self._status_history[-1] if self._status_history else None

    # ==================== загрузка данных ====================

    def _auto_refresh_tick(self) -> None:
        """Тик автообновления: грузим только пока страница видима (как hidden-чек)."""
        if not self.isVisible():
            return
        log("автообновление страницы «Процессы»", "DEBUG", component="qtui.processes")
        self._load_all()

    def _load_all(self) -> None:
        """loadAll(): cfg (GET /api/process-rules) + status (GET .../status).

        Как Promise.all в вебе: рендерим, когда пришли ОБА ответа (статус
        использует cfg.enabled как фолбэк, поэтому порядок прихода не важен).
        """
        self._set_loading(True, "Загрузка…")
        svc = get_service()
        self._pending_cfg: Any = None
        self._pending_status: Any = None

        def on_cfg(cfg_raw: Any) -> None:
            self._pending_cfg = _data_of(cfg_raw)
            self._maybe_render_loaded()

        def on_status(st_raw: Any) -> None:
            self._pending_status = _data_of(st_raw)
            self._maybe_render_loaded()

        def make_error(what: str) -> Callable[[str], None]:
            def on_error(message: str) -> None:
                # Половина пары не пришла — рендер не состоится, loading снимаем.
                self._pending_cfg = None
                self._pending_status = None
                self._set_loading(False)
                self._notify_error(message)

            return on_error

        self._call_service(lambda: svc.process_rules_list(), on_cfg, make_error("rules"))
        self._call_service(lambda: svc.process_rules_status(), on_status, make_error("status"))
        # Секция per-process политики грузится параллельно с rules/status.
        self._load_policies()

    def _maybe_render_loaded(self) -> None:
        """Рендер после прихода обоих ответов loadAll (аналог await Promise.all)."""
        if self._pending_cfg is None or self._pending_status is None:
            return
        cfg = self._pending_cfg if isinstance(self._pending_cfg, dict) else {}
        st = self._pending_status if isinstance(self._pending_status, dict) else {}
        self._pending_cfg = None
        self._pending_status = None
        self._render_rules(cfg)
        # В вебе: renderStatus({...st, enabled: st.enabled ?? cfg.enabled}).
        merged = dict(st)
        if "enabled" not in merged:
            merged["enabled"] = self._cfg_enabled
        self._render_status(merged)
        self._render_matched(st.get("matched"))
        self._render_ips(st)
        self._set_loading(False)

    def _set_loading(self, on: bool, text: str = "Загрузка…") -> None:
        self._loading_label.setText(text)
        self._loading_label.setVisible(on)

    # ==================== рендер ====================

    def _render_status(self, st: dict[str, Any]) -> None:
        """renderStatus(): диагностика + kv-поля статуса резолвера."""
        enabled = bool(st.get("enabled"))
        running = bool(st.get("running"))
        if not enabled:
            state, ico, text = "idle", "⏸", "Исключение процессов выключено (process_rules.enabled = false)"
        elif running:
            state, ico, text = "running", "▶", "Исключение процессов включено, резолвер работает по расписанию"
        else:
            state, ico, text = "learning", "⏸", "Включено, но резолвер не запущен (сервис остановлен?)"
        self._diag_label.setText(f"{ico} {text}")
        self._diag_label.setProperty("state", state)
        self._diag_label.style().unpolish(self._diag_label)
        self._diag_label.style().polish(self._diag_label)

        self._st_enabled.setText(_fmt_bool(enabled))
        self._st_running.setText(_fmt_bool(running))
        self._st_last_tick.setText(_fmt_ts_full(st.get("last_tick")))
        excluded = st.get("excluded_ips")
        self._st_excluded.setText(str(excluded) if excluded is not None else "—")
        hups = st.get("hups_sent")
        self._st_hups.setText(str(hups) if hups is not None else "—")
        self._st_exclude_file.setText(str(st["exclude_file"]) if st.get("exclude_file") else "—")

    def _render_rules(self, cfg: Any) -> None:
        """renderRules(): таблица правил + поля секции (enabled, interval_sec).

        Активные (в фокусе) поля не затираем — как document.activeElement в вебе.
        """
        cfg = cfg if isinstance(cfg, dict) else {}
        rules = cfg.get("rules") if isinstance(cfg.get("rules"), list) else []
        self._cfg_enabled = bool(cfg.get("enabled")) if "enabled" in cfg else None
        if not self._enabled_cb.hasFocus():
            self._enabled_cb.setChecked(bool(cfg.get("enabled")))
        interval = cfg.get("interval_sec")
        if not self._interval_spin.hasFocus() and interval is not None:
            try:
                self._interval_spin.setValue(int(float(interval)))
            except (TypeError, ValueError):
                pass

        self._rules_table.setRowCount(0)
        self._rule_rows = []
        self._rules_empty.setVisible(not rules)
        self._rules_count.setText(f"{len(rules)} шт." if rules else "")
        for r in rules:
            if not isinstance(r, dict):
                continue
            name = str(r.get("name") or "")
            pattern = str(r.get("pattern") or "")
            row = self._rules_table.rowCount()
            self._rules_table.insertRow(row)
            name_item = QTableWidgetItem(name)
            name_item.setFont(_mono_font())
            self._rules_table.setItem(row, 0, name_item)
            pattern_item = QTableWidgetItem(pattern)
            pattern_item.setFont(_mono_font())
            self._rules_table.setItem(row, 1, pattern_item)

            cb = QCheckBox()
            cb.setToolTip("Включить/выключить правило (POST toggle)")
            # blockSignals: программное setChecked не должно стрелять toggle —
            # в вебе присваивание cb.checked тоже не вызывает событие change.
            cb.blockSignals(True)
            cb.setChecked(bool(r.get("enabled")))
            cb.blockSignals(False)
            # stateChanged, а не toggled: как change-обработчик в вебе.
            cb.stateChanged.connect(lambda _state, n=name: self._on_toggle(n))
            self._rules_table.setCellWidget(row, 2, cb)

            delete_btn = QPushButton("✕")
            delete_btn.setObjectName("btn-ghost")
            delete_btn.setToolTip(f"Удалить правило «{name}»")
            delete_btn.clicked.connect(lambda _checked=False, n=name: self._on_remove(n))
            self._rules_table.setCellWidget(row, 3, delete_btn)

            self._rule_rows.append({"name": name, "pattern": pattern, "checkbox": cb})

    def _render_matched(self, matched: Any) -> None:
        """renderMatched(): правило → список PID'ов."""
        self._matched_table.setRowCount(0)
        entries = list(matched.items()) if isinstance(matched, dict) else []
        self._matched_empty.setVisible(not entries)
        for rule, pids in entries:
            pids_list = [str(p) for p in pids] if isinstance(pids, (list, tuple)) else []
            row = self._matched_table.rowCount()
            self._matched_table.insertRow(row)
            tag = QLabel(str(rule))
            tag.setObjectName("tag")
            self._matched_table.setCellWidget(row, 0, tag)
            item = QTableWidgetItem(", ".join(pids_list) if pids_list else "—")
            item.setFont(_mono_font())
            self._matched_table.setItem(row, 1, item)

    def _render_ips(self, st: dict[str, Any]) -> None:
        """renderIps(): chip'ы исключённых IP (не более MAX_IP_CHIPS) + mtime."""
        ip_list = [str(ip) for ip in st.get("excluded_ip_list")] if isinstance(
            st.get("excluded_ip_list"), (list, tuple)
        ) else []
        total = _num(st.get("excluded_ips"))
        total = int(total) if total is not None else len(ip_list)

        # Очищаем flow-раскладку.
        while self._ip_flow.count():
            item = self._ip_flow.takeAt(0)
            if item is not None and item.widget() is not None:
                item.widget().deleteLater()
        self._ip_empty.setVisible(not ip_list)
        self._ip_count.setText(f"всего: {total}" if total and total > 0 else "")
        for ip in ip_list[:MAX_IP_CHIPS]:
            chip = QLabel(ip)
            chip.setObjectName("chip")
            self._ip_flow.addWidget(chip)
        if len(ip_list) > MAX_IP_CHIPS:
            more = QLabel(f"+ ещё {len(ip_list) - MAX_IP_CHIPS}")
            more.setObjectName("chip")
            more.setProperty("default", True)
            self._ip_flow.addWidget(more)
        self._ip_mtime.setText(_fmt_ts_full(st.get("exclude_file_mtime")))

    # ==================== действия ====================

    def _collect_rules(self) -> list[dict[str, Any]]:
        """collectRulesFromDom(): правила из таблицы (имя/pattern + чекбокс строки)."""
        rules: list[dict[str, Any]] = []
        for row in self._rule_rows:
            name = row["name"]
            pattern = row["pattern"]
            if not name or not pattern:
                continue
            cb = row["checkbox"]
            rules.append({"name": name, "pattern": pattern, "enabled": bool(cb and cb.isChecked())})
        return rules

    def _on_toggle(self, name: str) -> None:
        """Тоггл правила чекбоксом → POST toggle, затем перезагрузка (при ошибке — вернуть чекбокс)."""
        checkbox = next((r["checkbox"] for r in self._rule_rows if r["name"] == name), None)
        enabled = bool(checkbox and checkbox.isChecked())
        svc = get_service()

        def on_done(_data: Any) -> None:
            self._notify(f"Правило «{name}»: {'включено' if enabled else 'выключено'}", "success", 3000)

        def on_error(message: str) -> None:
            self._notify_error(message)

        # finally в вебе: перезагрузка и при успехе, и при ошибке.
        self._call_service(
            lambda: svc.process_rules_toggle({"name": name, "enabled": enabled}), on_done, on_error
        )
        self._load_all()

    def _on_remove(self, name: str) -> None:
        """Удаление правила ✕ → подтверждение → POST remove."""
        ok = _confirm(
            self,
            "Удалить правило?",
            f"Удалить правило «{name}» из process-rules?",
            "🗑 Удалить",
        )
        if not ok:
            return
        svc = get_service()

        def on_done(_data: Any) -> None:
            self._notify(f"Правило «{name}» удалено", "success", 3000)
            self._load_all()

        self._call_service(lambda: svc.process_rules_remove({"name": name}), on_done, self._notify_error)

    def _on_add(self) -> None:
        """Добавление правила из формы → POST add (regex не валидируем на клиенте)."""
        name = self._new_name.text().strip()
        pattern = self._new_pattern.text().strip()
        if not name:
            self._notify("Укажите имя правила", "error", 3000)
            return
        if not pattern:
            self._notify("Укажите regex pattern", "error", 3000)
            return
        enabled = self._new_enabled.isChecked()
        svc = get_service()

        def on_done(_data: Any) -> None:
            self._notify(f"Правило «{name}» добавлено", "success", 3000)
            self._new_name.setText("")
            self._new_pattern.setText("")
            self._load_all()

        self._call_service(
            lambda: svc.process_rules_add({"name": name, "pattern": pattern, "enabled": enabled}),
            on_done,
            self._notify_error,
        )

    def _on_save(self) -> None:
        """«Сохранить» → PUT /api/process-rules со всеми rules из таблицы."""
        interval = _num(self._interval_spin.value())
        payload: dict[str, Any] = {
            "enabled": self._enabled_cb.isChecked(),
            "rules": self._collect_rules(),
        }
        if interval is not None and interval > 0:
            payload["interval_sec"] = int(interval)
        svc = get_service()

        def on_done(_data: Any) -> None:
            self._notify("Настройки process-rules сохранены", "success", 3500)
            self._load_all()

        self._call_service(lambda: svc.process_rules_save(payload), on_done, self._notify_error)

    def _on_run(self) -> None:
        """«▶ Пересчитать» → POST run (ручной цикл резолва + hup)."""
        self._run_btn.setEnabled(False)
        self._run_btn.setText("⏳ Пересчёт…")
        svc = get_service()

        def restore() -> None:
            self._run_btn.setEnabled(True)
            self._run_btn.setText("▶ Пересчитать")

        def on_done(_data: Any) -> None:
            self._notify(
                "Цикл пересчёта выполнен: файл исключений обновлён, движку отправлен hup",
                "success",
                4000,
            )
            self._load_all()
            restore()

        def on_error(message: str) -> None:
            self._notify_error(message)
            restore()

        self._call_service(lambda: svc.process_rules_run(), on_done, on_error)

    # ==================== per-process политика (§4–§5) ====================

    def _policy_readers(self) -> tuple[Callable[[], Any] | None, Callable[[], Any] | None]:
        """(GET /api/processes/observed, GET /api/process-policies) из сервиса.

        Возвращает ``(None, None)``, если бэкенд §5 ещё не собран: страница в этом
        случае не падает, секция показывает пояснение.
        """
        svc = get_service()
        return _svc_method(svc, _OBSERVED_METHODS), _svc_method(svc, _POLICIES_GET_METHODS)

    def _load_policies(self) -> None:
        """Секция политики: наблюдаемые процессы + текущие policies (контракт §5)."""
        observed_fn, policies_fn = self._policy_readers()
        self._policy_supported = observed_fn is not None or policies_fn is not None
        self._pending_observed = _UNSET
        self._pending_policies = _UNSET
        if not self._policy_supported:
            log(
                "per-process политика: сервис не отдаёт /api/processes/observed",
                "DEBUG",
                component="qtui.processes",
            )
            self._render_policies([], {})
            return

        def on_observed(payload: Any) -> None:
            self._pending_observed = _data_of(payload)
            self._maybe_render_policies()

        def on_policies(payload: Any) -> None:
            self._pending_policies = _data_of(payload)
            self._maybe_render_policies()

        if observed_fn is not None:
            self._call_service(observed_fn, on_observed, self._on_policy_load_error)
        else:
            self._pending_observed = {"processes": []}
        if policies_fn is not None:
            self._call_service(policies_fn, on_policies, self._on_policy_load_error)
        else:
            self._pending_policies = {}

    def _maybe_render_policies(self) -> None:
        """Рендер секции, когда пришли оба ответа (аналог Promise.all в вебе)."""
        if self._pending_observed is _UNSET or self._pending_policies is _UNSET:
            return
        observed = self._pending_observed
        config = self._pending_policies
        self._pending_observed = _UNSET
        self._pending_policies = _UNSET
        processes = observed.get("processes") if isinstance(observed, dict) else observed
        if not isinstance(processes, (list, tuple)):
            processes = []
        self._render_policies(list(processes), config if isinstance(config, dict) else {})

    def _on_policy_load_error(self, message: str) -> None:
        """Ошибка GET секции: рендер не состоится — показываем её в зоне статуса."""
        self._pending_observed = _UNSET
        self._pending_policies = _UNSET
        self._notify_error(message)

    def _render_policies(self, processes: list[Any], config: dict[str, Any]) -> None:
        """renderPolicies(): таблица наблюдаемых процессов + селекторы политики.

        Пока пользователь правит селектор (фокус открытого комбо/спина) или ждёт
        отправки — таблицу не пересобираем, данные доедут следующим тиком.
        """
        if self._policy_edit_busy():
            return
        configured_raw = config.get("policies")
        configured: dict[str, str] = {}
        if isinstance(configured_raw, dict):
            for key, value in configured_raw.items():
                name = str(key or "").strip().lower()
                if name:
                    configured[name] = str(value or POLICY_AUTO)
        self._policy_policies = configured
        enabled = config.get("enabled")
        self._policy_state.setText(_fmt_bool(enabled) if "enabled" in config else "—")

        rows: list[dict[str, Any]] = []
        for item in processes:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip().lower()
            if not name:
                continue
            spec = item.get("policy")
            spec = spec.strip() if isinstance(spec, str) else ""
            rows.append(
                {
                    "name": name,
                    "pid": item.get("pid"),
                    "connections": item.get("connections"),
                    "last_seen": item.get("last_seen"),
                    "spec": spec or configured.get(name) or POLICY_AUTO,
                }
            )

        note = EMPTY_OBSERVED_NOTE if self._policy_supported else UNSUPPORTED_POLICY_NOTE
        self._policy_empty.setText(note)
        self._policy_empty.setVisible(not rows)
        self._policy_table.setVisible(bool(rows))
        self._policy_count.setText(f"{len(rows)} проц." if rows else "")

        signature = [(r["name"], r["pid"], r["connections"], r["spec"]) for r in rows]
        if signature == self._policy_signature:
            return
        self._policy_signature = signature

        self._policy_table.setRowCount(0)
        self._policy_rows = []
        for data in rows:
            row = self._policy_table.rowCount()
            self._policy_table.insertRow(row)
            name_item = QTableWidgetItem(str(data["name"]))
            name_item.setFont(_mono_font())
            name_item.setToolTip(f"Последнее наблюдение: {_fmt_last_seen(data['last_seen'])}")
            self._policy_table.setItem(row, 0, name_item)
            pid = data["pid"]
            pid_item = QTableWidgetItem("—" if pid is None else str(pid))
            pid_item.setFont(_mono_font())
            self._policy_table.setItem(row, 1, pid_item)
            connections = data["connections"]
            conn_item = QTableWidgetItem("—" if connections is None else str(connections))
            conn_item.setFont(_mono_font())
            self._policy_table.setItem(row, 2, conn_item)
            cell = self._make_policy_cell(str(data["name"]), str(data["spec"]))
            self._policy_table.setCellWidget(row, 3, cell["widget"])
            self._policy_rows.append(cell)

    def _make_policy_cell(self, name: str, spec: str) -> dict[str, Any]:
        """Селектор политики строки: комбо (авто/pass/стратегия N…) + номер стратегии."""
        kind, number = parse_policy_spec(spec)
        combo = QComboBox()
        for value, title in POLICY_KINDS:
            combo.addItem(title, value)
        index = combo.findData(kind)
        # blockSignals: программная установка (рендер) — не «изменение пользователя».
        combo.blockSignals(True)
        combo.setCurrentIndex(index if index >= 0 else 0)
        combo.blockSignals(False)
        combo.setToolTip(
            f"Политика для «{name}» (сейчас: {policy_label(spec)}). "
            "Применение перезапускает движок."
        )

        spin = QSpinBox()
        spin.setRange(STRATEGY_MIN, STRATEGY_MAX)
        spin.setObjectName("pp-strategy")
        spin.blockSignals(True)
        spin.setValue(number if number is not None else DEFAULT_STRATEGY_NO)
        spin.blockSignals(False)
        spin.setVisible(kind == POLICY_STRATEGY_KIND)
        spin.setToolTip("Номер стратегии circular-конфига (как strategy=N в логе)")

        combo.currentIndexChanged.connect(lambda _index, n=name: self._on_policy_kind_changed(n))
        spin.valueChanged.connect(lambda _value: self._on_policy_number_changed())

        widget = QWidget()
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(combo)
        layout.addWidget(spin, 1)
        return {"name": name, "combo": combo, "spin": spin, "widget": widget}

    def _policy_cell(self, name: str) -> dict[str, Any] | None:
        """Строка селекторов по имени процесса (None — строки уже нет)."""
        return next((cell for cell in self._policy_rows if cell["name"] == name), None)

    def _policy_edit_busy(self) -> bool:
        """Пользователь сейчас правит селектор или ждёт отправки — не пересобираем."""
        if self._policy_apply_timer.isActive():
            return True
        for cell in self._policy_rows:
            if cell["combo"].hasFocus() or cell["spin"].hasFocus():
                return True
            popup = cell["combo"].view()
            if popup is not None and popup.isVisible():
                return True
        return False

    def _on_policy_kind_changed(self, name: str) -> None:
        """Смена вида политики: «стратегия N…» раскрывает номер, остальное скрывает."""
        cell = self._policy_cell(name)
        if cell is None:
            return
        strategy = str(cell["combo"].currentData()) == POLICY_STRATEGY_KIND
        cell["spin"].setVisible(strategy)
        for row in range(self._policy_table.rowCount()):
            if self._policy_table.cellWidget(row, 3) is cell["widget"]:
                self._policy_table.resizeRowToContents(row)
                break
        if strategy:
            # Фокус в номер: пользователь сразу вводит N, а debounce успевает
            # схлопнуть «выбрал стратегию + поправил номер» в один PUT/рестарт.
            cell["spin"].setFocus()
        self._schedule_policy_apply()

    def _on_policy_number_changed(self) -> None:
        """Правка номера стратегии: применяем после паузы, а не на каждый шаг."""
        self._schedule_policy_apply()

    def _schedule_policy_apply(self) -> None:
        """Debounce применения: серия изменений → один PUT (и один рестарт движка)."""
        self._policy_apply_timer.start()

    def _collect_policies(self) -> dict[str, str]:
        """Все правила целиком: известные бэкенду + текущее состояние селекторов."""
        policies = dict(self._policy_policies)
        for cell in self._policy_rows:
            kind = str(cell["combo"].currentData() or POLICY_AUTO)
            try:
                policies[cell["name"]] = format_policy_spec(kind, cell["spin"].value())
            except ValueError:  # диапазон держит сам спин — страховка от кривого номера
                continue
        return policies

    def _apply_policies(self) -> None:
        """PUT /api/process-policies {policies} → регенерация runtime-lua + рестарт движка."""
        save = _svc_method(get_service(), _POLICIES_SAVE_METHODS)
        if save is None:
            self._notify(
                "Сервис не поддерживает /api/process-policies (эндпоинт §5 ещё не в бэкенде)",
                "error",
            )
            return
        payload: dict[str, Any] = {"policies": self._collect_policies()}

        def on_done(data: Any) -> None:
            saved = _data_of(data)
            restarted = bool(saved.get("restarted")) if isinstance(saved, dict) else False
            # Бэкенд сам говорит, перезапускал ли движок (незапущенный получает
            # новый конфиг при следующем старте) — не приписываем себе лишнего.
            tail = (
                "движок перезапущен"
                if restarted
                else "движок не запущен — политика применится при его старте"
            )
            self._notify(f"Политика по процессам сохранена: {tail}", "success", 5000)
            self._load_policies()

        self._call_service(lambda: save(payload), on_done, self._notify_error)


def create_page(bridge: Any, call_service: Callable[..., None]) -> QWidget:
    """Точка входа страницы для реестра orch.qtui.pages (контракт стыка)."""
    return ProcessesPage(bridge, call_service)
