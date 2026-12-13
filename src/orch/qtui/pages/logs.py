"""Страница «Логи» (история запусков) — Qt-перенос js/pages/logs.js.

Поведение 1:1 с веб-фронтом (src/orch/ui/static/js/pages/logs.js,
разметка #page-logs в index.html):

- список сохранённых логов движка: ``svc.logs_list()`` → [{log_id, size, created}];
- просмотр хвоста лога (до 1 МБ с диска): ``svc.log_read(log_id, max_bytes)``
  — read-only моноширинный просмотр (QPlainTextEdit, Consolas);
- удаление одного лога: ``svc.log_delete(log_id)`` с confirm;
- очистка всех логов: ``svc.logs_clear()`` с confirm;
- метка экземпляра движка у каждой строки ([engines], docs/engine-instances.md
  §Логи): имя берём из id/имени файла ``orchestra_<name>_*.log``, id без имени —
  primary-экземпляр («общий»); фильтр-чипы «все / общий / игры» рядом с
  тулбаром, полный список держим в памяти (фильтр не ходит в сервис).

Все обращения к сервису — ТОЛЬКО через переданный ``call_service`` (op
выполняется в QThreadPool-воркере, колбэки приходят в UI-потоке). Ошибки
показываются инлайн-зоной статуса (аналог toast), деструктивные действия —
QMessageBox.question (аналог confirmModal). Цвета не хардкодим — тёмная
тема придёт из orch/qtui/theme.qss на QApplication; монолитный шрифт для
id лога и текста лога задаём явно (QFont("Consolas")).
"""
from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

# get_service импортируется только чтобы строить op-callable для call_service;
# имя берётся в момент вызова op — тесты подменяют атрибут модуля.
from orch.service.commands import get_service

# Хвост лога читаем с диска (до 1 МБ) — поэтому только через call_service
# (значение = REST /api/logs/{id}?max_bytes=1048576 в api.py).
_MAX_LOG_TAIL_BYTES = 1_048_576


# ---- Метки экземпляров движка ([engines], docs/engine-instances.md §Логи) -------
# Файл лога экземпляра называется orchestra_<name>_<id>.log (runner:
# _log_prefix = f"orchestra_{instance_name}"), а logs_list() отдаёт log_id без
# префикса «orchestra_». Имя экземпляра поэтому достаём из обоих вариантов id;
# id без имени — это primary-экземпляр («общий»): его поток и ведёт сервис.
_LOG_FILE_PREFIX = "orchestra_"
_LOG_FILE_SUFFIX = ".log"

# Известные имена экземпляров из DEFAULT_ENGINE_INSTANCES (docs/engine-instances.md):
# «general» — общий трафик, «games» — игры. Порядок = порядок чипов в UI.
KNOWN_INSTANCES: tuple[str, ...] = ("general", "games")

# Подписи экземпляров в UI; незнакомые имена показываем как в конфиге.
INSTANCE_LABELS: dict[str, str] = {"general": "общий", "games": "игры"}

# Primary-экземпляр (его логи видны странице: logs_list → ensure_runner()).
DEFAULT_PRIMARY_INSTANCE = "general"


def instance_of_log_id(log_id: Any, names: tuple[str, ...] = KNOWN_INSTANCES) -> str | None:
    """Имя экземпляра по id лога: ``orchestra_<name>_<id>`` / ``<name>_<id>``.

    ``None`` — имя в id не указано (id вида «20250101_120000») — это лог
    primary-экземпляра.
    """
    text = str(log_id or "").strip()
    if text.lower().endswith(_LOG_FILE_SUFFIX):
        text = text[: -len(_LOG_FILE_SUFFIX)]
    if text.startswith(_LOG_FILE_PREFIX):
        text = text[len(_LOG_FILE_PREFIX):]
    # Длинные имена первыми: «games_2» и «games» не должны спорить за префикс.
    for name in sorted(names, key=len, reverse=True):
        if text == name or text.startswith(name + "_"):
            return name
    return None


def instance_label(name: Any, primary: str | None = DEFAULT_PRIMARY_INSTANCE) -> str:
    """Подпись экземпляра в UI: primary → «общий», games → «игры», иначе имя."""
    text = str(name or "")
    if not text:
        return ""
    if primary and text == primary:
        return INSTANCE_LABELS.get(text, "общий")
    return INSTANCE_LABELS.get(text, text)


def _mono_font() -> QFont:
    """Монолитный шрифт для логов/id — задаём явно, независимо от темы."""
    font = QFont("Consolas")
    font.setStyleHint(QFont.StyleHint.Monospace)
    return font


def _data_of(payload: Any) -> Any:
    """JS dataOf(): payload с обёрткой {data: ...} разворачиваем, иначе как есть."""
    if isinstance(payload, dict) and "data" in payload:
        return payload.get("data")
    return payload


def _fmt_bytes(n: Any) -> str:
    """JS dom.js fmtBytes(): B / KB / MB / GB с одним знаком после запятой."""
    try:
        n = float(n) or 0.0
    except (TypeError, ValueError):
        n = 0.0
    if n < 1024:
        return f"{int(n)} B"
    if n < 1024**2:
        return f"{n / 1024:.1f} KB"
    if n < 1024**3:
        return f"{n / 1024**2:.1f} MB"
    return f"{n / 1024**3:.2f} GB"


class _LogViewDialog(QDialog):
    """Просмотр хвоста лога — аналог модалки #logview-overlay.

    Модальность ставим через setModal()+show(): ввод родителю блокируется,
    но поток не блокируется (call_service-колбэки долетают в UI-поток, а
    тесты не зависают в exec()).
    """

    def __init__(self, parent: QWidget | None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Лог")
        self.setModal(True)
        self.resize(860, 600)

        root = QVBoxLayout(self)
        self.title_label = QLabel("")
        root.addWidget(self.title_label)

        # Аналог <pre id="logview-tail" class="log-view mono modal-log">:
        # read-only, монолитный шрифт явно.
        self.tail_box = QPlainTextEdit()
        self.tail_box.setReadOnly(True)
        self.tail_box.setFont(_mono_font())
        self.tail_box.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        root.addWidget(self.tail_box, 1)

        btn_row = QHBoxLayout()
        btn_close = QPushButton("Закрыть")
        btn_close.clicked.connect(self.reject)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_close)
        root.addLayout(btn_row)

    def set_title(self, text: str) -> None:
        self.title_label.setText(text)

    def show_loading(self) -> None:
        """Плейсхолдер «Загрузка…» на время чтения хвоста (как в js)."""
        self.tail_box.setPlainText("Загрузка…")

    def set_tail(self, text: str) -> None:
        self.tail_box.setPlainText(text)


class _LogsPage(QWidget):
    """Страница «Логи»: список + просмотр + удаление + очистка всех."""

    def __init__(self, bridge: Any, call_service: Callable[..., None]) -> None:
        super().__init__()
        # bridge — QObject с сигналами status/log/... (duck typing); эта
        # страница в вебе на события не подписана, объект только храним.
        self._bridge = bridge
        self._call_service = call_service
        self._loaded_once = False  # аналог loadedOnce в app.js — ленивая загрузка
        self._viewer: _LogViewDialog | None = None
        # Метки экземпляров ([engines]): полный список логов + выбранный фильтр.
        self._all_logs: list[dict] = []
        self._instance_filter = ""  # "" — все, иначе имя экземпляра

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        title = QLabel("Логи")
        root.addWidget(title)
        desc = QLabel(
            "Каждый запуск оркестратора создаёт новый лог с уникальным ID. "
            "Старые логи удаляются автоматически."
        )
        desc.setWordWrap(True)
        root.addWidget(desc)

        # Тулбар: ↻ Обновить + 🗑 Очистить все (аналог .toolbar в html).
        toolbar = QHBoxLayout()
        self.btn_reload = QPushButton("↻ Обновить")
        self.btn_reload.clicked.connect(self._reload)
        self.btn_clear_all = QPushButton("🗑 Очистить все")
        self.btn_clear_all.clicked.connect(self._clear_all_clicked)
        toolbar.addWidget(self.btn_reload)
        toolbar.addWidget(self.btn_clear_all)
        toolbar.addStretch(1)
        root.addLayout(toolbar)

        # Фильтр по экземпляру движка ([engines], docs/engine-instances.md §Логи):
        # «все / общий / игры». Метка экземпляра есть у каждой строки лога —
        # по имени файла orchestra_<name>_*.log (id без имени = «общий»).
        instance_row = QHBoxLayout()
        instance_row.setSpacing(6)
        instance_lbl = QLabel("Экземпляр:")
        instance_row.addWidget(instance_lbl)
        self._instance_group = QButtonGroup(self)
        self._instance_group.setExclusive(True)
        self._instance_chips: dict[str, QPushButton] = {}
        for name, text, tip in (
            ("", "все", "Логи всех экземпляров"),
            *[
                (
                    name,
                    instance_label(name),
                    f"Только логи экземпляра «{instance_label(name)}»",
                )
                for name in KNOWN_INSTANCES
            ],
        ):
            chip = QPushButton(text)
            chip.setObjectName("chipToggle")
            chip.setCheckable(True)
            chip.setToolTip(tip)
            chip.setChecked(name == "")
            chip.clicked.connect(lambda _checked=False, n=name: self._set_instance_filter(n))
            self._instance_group.addButton(chip)
            self._instance_chips[name] = chip
            instance_row.addWidget(chip)
        instance_row.addStretch(1)
        root.addLayout(instance_row)

        # Список логов — карточки-строки (аналог .cards-col #logs-list).
        self._list = QListWidget()
        root.addWidget(self._list, 1)

        # Аналог .empty-note #logs-empty.
        self.empty_note = QLabel("Нет сохранённых логов")
        self.empty_note.setVisible(False)
        root.addWidget(self.empty_note)

        # Инлайн-зона статуса: успехи (аналог toast) и ошибки (traceback
        # выделяется мышью).
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        root.addWidget(self.status_label)

    # ==================== служебное ====================

    def _set_status(self, message: str) -> None:
        """Инлайн-статус: аналоги toast/toastError со страницы."""
        self.status_label.setText(message)

    def _on_error(self, message: str) -> None:
        """on_error от call_service: строка с traceback — целиком в статус."""
        self._set_status(str(message))

    def _begin_loading(self) -> None:
        """Аналог setLoading: индикатор «Загрузка…» только если статус пуст —

        toast-сообщения («Лог удалён» и т.п.) успешным reload НЕ затираем:
        в вебе тост живёт 3.5 c, у нас статус-зона персистентна.
        """
        if not self.status_label.text():
            self._set_status("Загрузка…")

    def _end_loading(self) -> None:
        """Сбрасываем только индикатор загрузки, не чужой toast/ошибку."""
        if self.status_label.text() == "Загрузка…":
            self._set_status("")

    # ==================== загрузка списка ====================

    def _reload(self) -> None:
        """GET /api/logs → svc.logs_list(): список [{log_id, size, created}]."""
        self._begin_loading()

        def op() -> Any:
            svc = get_service()
            return svc.logs_list()

        self._call_service(op, self._on_logs_loaded, self._on_error)

    def _on_logs_loaded(self, payload: Any) -> None:
        logs = _data_of(payload)
        if not isinstance(logs, list):
            logs = []
        # Полный список держим у себя: фильтр по экземпляру перерисовывает
        # видимую часть без повторного запроса к сервису.
        self._all_logs = [item for item in logs if isinstance(item, dict)]
        self._render_rows()
        self._end_loading()

    def _set_instance_filter(self, name: str) -> None:
        """Чип экземпляра: "" (все) либо имя экземпляра — перерисовать список."""
        self._instance_filter = str(name or "")
        for chip_name, chip in self._instance_chips.items():
            checked = chip_name == self._instance_filter
            if chip.isChecked() != checked:
                chip.blockSignals(True)
                chip.setChecked(checked)
                chip.blockSignals(False)
        self._render_rows()

    def _instance_of(self, log_id: Any) -> str:
        """Экземпляр лога: из id/имени файла, иначе primary («общий»)."""
        return instance_of_log_id(log_id) or DEFAULT_PRIMARY_INSTANCE

    def _instance_of_row(self, item: dict) -> str:
        name = str(item.get("instance") or "")
        return name or self._instance_of(item.get("log_id"))

    def _render_rows(self) -> None:
        """Перерисовать список с учётом фильтра по экземпляру."""
        self._list.clear()
        shown = [
            item
            for item in self._all_logs
            if not self._instance_filter or self._instance_of_row(item) == self._instance_filter
        ]
        for item in shown:
            self._add_log_row(item)
        if self._all_logs and not shown:
            # Логи есть, но не этого экземпляра — пустой список объясняем честно
            self.empty_note.setText("Нет логов выбранного экземпляра")
        else:
            self.empty_note.setText("Нет сохранённых логов")
        self.empty_note.setVisible(not shown)

    def _add_log_row(self, item: dict) -> None:
        """Карточка-строка лога: id · метка экземпляра · размер · дата · Просмотреть · Удалить."""
        log_id = str(item.get("log_id", ""))
        size = item.get("size", 0)
        created = str(item.get("created") or "")
        meta = _fmt_bytes(size) + (f" · {created}" if created else "")
        instance_name = self._instance_of_row(item)
        instance_text = instance_label(instance_name) or instance_name

        row = QWidget()
        row_lay = QHBoxLayout(row)
        row_lay.setContentsMargins(8, 4, 8, 4)
        row_lay.setSpacing(10)

        id_label = QLabel(log_id)
        id_label.setFont(_mono_font())  # аналог .log-id { font-family: mono }
        # Метка экземпляра (создаётся ПОСЛЕ id: первый QLabel строки — id,
        # на это опираются тесты стиля монолитного шрифта).
        instance_label_widget = QLabel(instance_text)
        instance_label_widget.setObjectName(f"log-instance-{log_id}")
        instance_label_widget.setToolTip(
            f"Экземпляр движка: {instance_text} "
            f"(файл orchestra_{instance_name}_{log_id}.log)"
        )
        meta_label = QLabel(meta)  # аналог .log-meta (muted — отдаём теме)
        btn_view = QPushButton("👀 Просмотреть")
        btn_view.setObjectName(f"log-view-{log_id}")
        btn_view.clicked.connect(lambda _checked=False, lid=log_id: self._view_tail(lid))
        btn_delete = QPushButton("🗑 Удалить")
        btn_delete.setObjectName(f"log-delete-{log_id}")
        btn_delete.clicked.connect(lambda _checked=False, lid=log_id: self._delete_clicked(lid))

        row_lay.addWidget(id_label)
        row_lay.addWidget(instance_label_widget)
        row_lay.addWidget(meta_label, 1)
        row_lay.addWidget(btn_view)
        row_lay.addWidget(btn_delete)

        list_item = QListWidgetItem(self._list)
        list_item.setSizeHint(row.sizeHint())
        self._list.addItem(list_item)
        self._list.setItemWidget(list_item, row)

    # ==================== просмотр хвоста ====================

    def _view_tail(self, log_id: str) -> None:
        """GET /api/logs/{id} → svc.log_read(id, 1 MiB) — только call_service."""
        viewer = _LogViewDialog(self)
        viewer.set_title(f"Лог {log_id}")
        viewer.show_loading()
        viewer.show()
        self._viewer = viewer

        def op() -> Any:
            svc = get_service()
            return svc.log_read(log_id, _MAX_LOG_TAIL_BYTES)

        def on_done(payload: Any) -> None:
            data = _data_of(payload)
            if not isinstance(data, dict):
                data = {}
            # Как в js: пустой хвост показываем как «(пусто)».
            viewer.set_tail(str(data.get("tail") or "(пусто)"))

        def on_error(message: str) -> None:
            # Как в js: при ошибке хвост очищаем, ошибку — в toast (у нас — статус).
            viewer.set_tail("")
            self._on_error(message)

        self._call_service(op, on_done, on_error)

    # ==================== удаление / очистка ====================

    def _delete_clicked(self, log_id: str) -> None:
        """DELETE /api/logs/{id} — деструктивное, с confirm (QMessageBox)."""
        answer = QMessageBox.question(
            self,
            "Удалить лог?",
            f"Лог {log_id} будет удалён безвозвратно.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        def op() -> Any:
            svc = get_service()
            return svc.log_delete(log_id)

        def on_done(_payload: Any) -> None:
            self._set_status(f"Лог {log_id} удалён")
            self._reload()

        self._call_service(op, on_done, self._on_error)

    def _clear_all_clicked(self) -> None:
        """POST /api/logs/clear → svc.logs_clear() — деструктивное, с confirm."""
        answer = QMessageBox.question(
            self,
            "Очистить все логи?",
            "Все сохранённые логи оркестратора будут удалены.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        def op() -> Any:
            svc = get_service()
            return svc.logs_clear()

        def on_done(_payload: Any) -> None:
            self._set_status("Логи удалены")
            self._reload()

        self._call_service(op, on_done, self._on_error)

    # ==================== показ страницы ====================

    def showEvent(self, event) -> None:  # noqa: N802 (Qt-имя)
        super().showEvent(event)
        # Ленивая первая загрузка — аналог pageLoaders/loadedOnce в app.js.
        if not self._loaded_once:
            self._loaded_once = True
            self._reload()


def create_page(bridge: Any, call_service: Callable[..., None]) -> QWidget:
    """Точка входа страницы по контракту реестра orch.qtui.pages."""
    return _LogsPage(bridge, call_service)
