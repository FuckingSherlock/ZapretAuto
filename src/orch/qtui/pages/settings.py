# -*- coding: utf-8 -*-
"""Страница «Настройки» — Qt-перенос js/pages/settings.js (+ блок #page-settings).

- GET/PUT /api/settings → svc.settings_get / svc.settings_update: секция «Общее»
  (strict_detection, keep_debug_file, discord-пороги, lock/unlock-пороги,
  lock_fails_tcp/udp) и ключи [priors] (priors_*);
- GET/PUT /api/probes/config → svc.probes_config_get / svc.probes_config_update:
  секция [probes]; чтение приоров — svc.priors_get (паритет loadProbesPriors);
- GET /api/status → svc.status: zapret_root и состояние зеркала движка;
- POST /api/import/zapretgui → svc.import_zapretgui: разовый импорт обучения;
- POST /api/engine/restart → svc.engine_restart: рестарт живого движка.

Контракт стыка: create_page(bridge, call_service) -> QWidget; все обращения
к сервису — только через call_service (op в воркере, колбэки в UI-потоке).
"""
from __future__ import annotations

import json
from typing import Any, Callable

from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from orch.service.commands import get_service  # только для построения op-callable

# Предупреждение для операций, рестартящих движок (паритет js/modal.js).
RESTART_WARNING = (
    "Движок будет перезапущен. UDP-локи (голос) сбросятся — нужен перезаход в канал."
)


def _confirm(parent: QWidget | None, title: str, text: str, ok_text: str) -> bool:
    """Модальное подтверждение (аналог confirmModal). Отдельная функция модуля —
    чтобы тесты подменяли её monkeypatch-ем (offscreen exec блокирует цикл)."""
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)
    ok = box.addButton(ok_text, QMessageBox.ButtonRole.AcceptRole)
    box.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
    box.exec()
    return box.clickedButton() is ok


def _data_of(payload: Any) -> Any:
    """{ok, data} → data (паритет dataOf): сервис отдаёт данные напрямую."""
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def _mono() -> QFont:
    """Монолитный шрифт для путей/адресов (аналог <code class="mono">)."""
    return QFont("Consolas")


def _first_line(text: str) -> str:
    """on_error приходит с traceback — для инлайн-зоны берём первую строку."""
    return (text or "").strip().splitlines()[0] if (text or "").strip() else "неизвестная ошибка"


def _num_row(layout: QVBoxLayout, caption: str, spin: QSpinBox) -> None:
    """Строка «подпись + числовое поле» (аналог label.num-row)."""
    row = QHBoxLayout()
    row.addWidget(QLabel(caption))
    row.addStretch(1)
    row.addWidget(spin)
    layout.addLayout(row)


class _SettingsPage(QWidget):
    """Страница «Настройки оркестратора»: формы + зеркало + импорт + рестарт."""

    def __init__(self, bridge: Any, call_service: Callable[..., None]) -> None:
        super().__init__()
        self._bridge = bridge  # duck typing: сигналы bridge (здесь не читаются)
        self._call = call_service
        # Последние ответы загрузки: поля [priors] заполняются, когда есть и
        # settings (приоритет), и priors (фолбэк), — паритет loadProbesPriors.
        self._settings_data: dict[str, Any] | None = None
        self._priors_data: dict[str, Any] | None = None
        # Счётчик завершившихся веток сохранения (settings + probes, паритет js).
        self._save_state: dict[str, int] = {"saved": 0, "failed": 0, "total": 0}
        self._save_errors: list[str] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        title = QLabel("Настройки оркестратора")
        title_font = QFont()
        title_font.setPointSize(14)
        title_font.setBold(True)
        title.setFont(title_font)
        root.addWidget(title)

        desc = QLabel(
            "Установка Zapret используется только для чтения. Путь Zapret меняется "
            "в config.toml приложения."
        )
        desc.setWordWrap(True)
        root.addWidget(desc)

        # ---- Карточка «Общее» ----
        common = QGroupBox("Общее")
        common.setObjectName("set-common-card")
        common_layout = QVBoxLayout(common)

        self._strict = QCheckBox("Строгий детектор (strict_detection)")
        self._strict.setObjectName("set-strict")
        common_layout.addWidget(self._strict)

        self._keepdebug = QCheckBox("Сохранять debug-файл движка (keep_debug_file)")
        self._keepdebug.setObjectName("set-keepdebug")
        common_layout.addWidget(self._keepdebug)

        self._discord_restart = QCheckBox("Авто-рестарт Discord при фейлах")
        self._discord_restart.setObjectName("set-discord-restart")
        common_layout.addWidget(self._discord_restart)

        self._discord_fails = QSpinBox()
        self._discord_fails.setObjectName("set-discord-fails")
        self._discord_fails.setRange(1, 99)
        _num_row(common_layout, "Порог fails Discord для рестарта:", self._discord_fails)

        self._lock_successes = QSpinBox()
        self._lock_successes.setObjectName("set-lock-successes")
        self._lock_successes.setRange(1, 99)
        _num_row(common_layout, "Успехов до автолока (lock_successes):", self._lock_successes)

        self._unlock_fails = QSpinBox()
        self._unlock_fails.setObjectName("set-unlock-fails")
        self._unlock_fails.setRange(1, 99)
        _num_row(common_layout, "Неудач до разблокировки (unlock_fails):", self._unlock_fails)

        # Пороги LOCK-фейлов [locks] (lock_fails_tcp/udp): читаются/пишутся через
        # /api/settings (svc.settings_update клампит по границам секции сам).
        self._lock_fails_tcp = QSpinBox()
        self._lock_fails_tcp.setObjectName("set-lock-fails-tcp")
        self._lock_fails_tcp.setRange(1, 10000)
        _num_row(common_layout, "Fails подряд до лока TCP (lock_fails_tcp):", self._lock_fails_tcp)

        self._lock_fails_udp = QSpinBox()
        self._lock_fails_udp.setObjectName("set-lock-fails-udp")
        self._lock_fails_udp.setRange(1, 10000)
        _num_row(common_layout, "Fails подряд до лока UDP (lock_fails_udp):", self._lock_fails_udp)

        save_row = QHBoxLayout()
        self._save_btn = QPushButton("💾 Сохранить")
        self._save_btn.setObjectName("settings-save")
        save_row.addWidget(self._save_btn)
        save_row.addStretch(1)
        common_layout.addLayout(save_row)
        root.addWidget(common)

        # ---- Карточка «Пробы и приоры» (сохраняются той же кнопкой «Сохранить») ----
        probes = QGroupBox("Пробы и приоры")
        probes.setObjectName("set-probes-card")
        probes_layout = QVBoxLayout(probes)

        self._probes_enabled = QCheckBox("Включить пробы (probes.enabled)")
        self._probes_enabled.setObjectName("set-probes-enabled")
        probes_layout.addWidget(self._probes_enabled)

        self._probes_interval = QSpinBox()
        self._probes_interval.setObjectName("set-probes-interval")
        self._probes_interval.setRange(5, 3600)
        _num_row(probes_layout, "Интервал цикла проб, сек (interval_sec):", self._probes_interval)

        self._probes_concurrency = QSpinBox()
        self._probes_concurrency.setObjectName("set-probes-concurrency")
        self._probes_concurrency.setRange(1, 128)
        _num_row(probes_layout, "Параллельных проб (concurrency):", self._probes_concurrency)

        self._probes_timeout = QSpinBox()
        self._probes_timeout.setObjectName("set-probes-timeout")
        self._probes_timeout.setRange(1, 60)
        _num_row(probes_layout, "Таймаут пробы, сек (timeout_sec):", self._probes_timeout)

        self._probes_max_targets = QSpinBox()
        self._probes_max_targets.setObjectName("set-probes-max-targets")
        self._probes_max_targets.setRange(1, 500)
        _num_row(probes_layout, "Макс. целей за цикл (max_targets):", self._probes_max_targets)

        self._priors_enabled = QCheckBox("Включить приоры и парковку (priors.enabled)")
        self._priors_enabled.setObjectName("set-priors-enabled")
        probes_layout.addWidget(self._priors_enabled)

        self._priors_park_fails = QSpinBox()
        self._priors_park_fails.setObjectName("set-priors-park-fails")
        self._priors_park_fails.setRange(1, 999)
        _num_row(probes_layout, "Fails подряд до парковки (park_after_fails):", self._priors_park_fails)

        self._priors_park_hours = QSpinBox()
        self._priors_park_hours.setObjectName("set-priors-park-hours")
        self._priors_park_hours.setRange(1, 720)
        _num_row(probes_layout, "Часов в парковке (park_hours):", self._priors_park_hours)

        hint = QLabel(
            "Секции [probes]/[priors] config.toml: запись через /api/probes/config "
            "и /api/settings, сохраняются кнопкой «Сохранить» выше."
        )
        hint.setWordWrap(True)
        probes_layout.addWidget(hint)
        root.addWidget(probes)

        # ---- Карточка «Рабочее пространство» ----
        workspace = QGroupBox("Рабочее пространство")
        workspace.setObjectName("set-workspace-card")
        workspace_layout = QVBoxLayout(workspace)

        root_row = QHBoxLayout()
        root_row.addWidget(QLabel("Установка Zapret (zapret_root):"))
        self._zapret_root = QLabel("—")
        self._zapret_root.setObjectName("set-zapret-root")
        self._zapret_root.setFont(_mono())
        root_row.addWidget(self._zapret_root, stretch=1)
        workspace_layout.addLayout(root_row)

        port_row = QHBoxLayout()
        port_row.addWidget(QLabel("Сервер API:"))
        self._hostport = QLabel("—")
        self._hostport.setObjectName("set-hostport")
        self._hostport.setFont(_mono())
        port_row.addWidget(self._hostport, stretch=1)
        workspace_layout.addLayout(port_row)

        restart_row = QHBoxLayout()
        self._restart_btn = QPushButton("🔁 Рестарт движка")
        self._restart_btn.setObjectName("btn-engine-restart")
        self._restart_btn.setToolTip("Рестарт движка оркестратора")
        restart_row.addWidget(self._restart_btn)
        restart_row.addStretch(1)
        workspace_layout.addLayout(restart_row)
        root.addWidget(workspace)

        # ---- Карточка «Зеркало движка» ----
        mirror = QGroupBox("Зеркало движка")
        mirror.setObjectName("set-mirror-card")
        mirror_layout = QVBoxLayout(mirror)

        self._mirror_state = QLabel("—")
        self._mirror_state.setObjectName("mirror-state")
        self._mirror_state.setWordWrap(True)
        mirror_layout.addWidget(self._mirror_state)

        buttons_row = QHBoxLayout()
        self._mirror_btn = QPushButton("🔍 Проверить зеркало")
        self._mirror_btn.setObjectName("btn-mirror-check")
        buttons_row.addWidget(self._mirror_btn)
        self._import_zg_btn = QPushButton("⬇ Импорт из zapretgui")
        self._import_zg_btn.setObjectName("btn-import-zg")
        buttons_row.addWidget(self._import_zg_btn)
        buttons_row.addStretch(1)
        mirror_layout.addLayout(buttons_row)
        root.addWidget(mirror)

        root.addStretch(1)

        # ---- Инлайн-зона статуса (замена toast-контейнеру) ----
        self._status = QLabel("")
        self._status.setObjectName("page-settings-status")
        self._status.setWordWrap(True)
        root.addWidget(self._status)

        # Все кнопки страницы дизейблятся на время «своей» операции call_service.
        self._save_btn.clicked.connect(lambda: self._save())
        self._mirror_btn.clicked.connect(lambda: self._check_mirror())
        self._import_zg_btn.clicked.connect(lambda: self._import_from_zg())
        self._restart_btn.clicked.connect(lambda: self._restart_engine())

        # Первичная загрузка (паритет loadSettingsPage = loadSettings +
        # loadProbesPriors + checkMirror): три независимых чтения через call_service.
        self._load_settings()
        self._load_probes_config()
        self._load_priors()
        self._check_mirror()

    # ---------------- загрузка (чтения через call_service) ----------------

    def _load_settings(self) -> None:
        """GET /api/settings → карточка «Общее» + host:port + [priors] (приоритет)."""
        self._call(
            lambda: get_service().settings_get(),
            self._on_settings_loaded,
            lambda text: self._load_error("settings", text),
        )

    def _load_probes_config(self) -> None:
        """GET /api/probes/config → карточка «Пробы» (паритет probesGetConfig)."""
        self._call(
            lambda: get_service().probes_config_get(),
            self._on_probes_loaded,
            lambda text: self._load_error("probes", text),
        )

    def _load_priors(self) -> None:
        """GET /api/priors → фолбэк для полей [priors] (паритет priorsGet)."""
        self._call(
            lambda: get_service().priors_get(),
            self._on_priors_loaded,
            lambda text: self._load_error("priors", text),
        )

    def _on_settings_loaded(self, payload: Any) -> None:
        """Заполнение «Общее» (паритет loadSettings из js)."""
        data = _data_of(payload) or {}
        self._settings_data = dict(data)
        self._strict.setChecked(bool(data.get("strict_detection")))
        self._keepdebug.setChecked(bool(data.get("keep_debug_file")))
        self._discord_restart.setChecked(bool(data.get("auto_restart_on_discord_fail")))
        self._discord_fails.setValue(int(data.get("discord_fails_for_restart") or 3))
        self._lock_successes.setValue(int(data.get("lock_successes") or 3))
        self._unlock_fails.setValue(int(data.get("unlock_fails") or 3))
        if data.get("lock_fails_tcp") is not None:
            self._lock_fails_tcp.setValue(int(data.get("lock_fails_tcp")))
        if data.get("lock_fails_udp") is not None:
            self._lock_fails_udp.setValue(int(data.get("lock_fails_udp")))
        host = data.get("host") or "127.0.0.1"
        port = data.get("port") or 8790
        self._hostport.setText(f"{host}:{port}")
        self._fill_priors_fields()

    def _on_probes_loaded(self, payload: Any) -> None:
        """Заполнение [probes] (паритет loadProbesPriors из js)."""
        cfg = _data_of(payload) or {}
        self._probes_enabled.setChecked(cfg.get("enabled") is not False)
        self._probes_interval.setValue(int(cfg.get("interval_sec") or 30))
        self._probes_concurrency.setValue(int(cfg.get("concurrency") or 24))
        self._probes_timeout.setValue(int(cfg.get("timeout_sec") or 5))
        self._probes_max_targets.setValue(int(cfg.get("max_targets") or 40))

    def _on_priors_loaded(self, payload: Any) -> None:
        """Запоминаем ответ /api/priors — фолбэк для полей [priors]."""
        self._priors_data = dict(_data_of(payload) or {})
        self._fill_priors_fields()

    def _fill_priors_fields(self) -> None:
        """Поля [priors]: settings.priors_* → priors_* → дефолты (паритет js).

        settings_get всегда возвращает priors_* — фолбэк через /api/priors
        оставлен для контракта (как в js: s.priors_* ?? pr.* ?? default).
        """
        settings = self._settings_data or {}
        priors = self._priors_data or {}
        enabled = settings.get("priors_enabled", priors.get("enabled"))
        self._priors_enabled.setChecked(enabled is not False)
        park_fails = settings.get("priors_park_after_fails", priors.get("park_after_fails"))
        self._priors_park_fails.setValue(int(park_fails) if park_fails is not None else 12)
        park_hours = settings.get("priors_park_hours", priors.get("park_hours"))
        self._priors_park_hours.setValue(int(park_hours) if park_hours is not None else 6)

    def _load_error(self, source: str, text: str) -> None:
        """Ошибка чтения при загрузке: инлайн-зона (паритет toastError в js)."""
        self._status.setText(f"⚠ [{source}] " + _first_line(text))

    # ---------------- сохранение ----------------

    def _save(self) -> None:
        """PUT /api/settings + PUT /api/probes/config (паритет saveSettings из js)."""
        patch = {
            "strict_detection": self._strict.isChecked(),
            "keep_debug_file": self._keepdebug.isChecked(),
            "auto_restart_on_discord_fail": self._discord_restart.isChecked(),
            "discord_fails_for_restart": self._discord_fails.value(),
            "lock_successes": self._lock_successes.value(),
            "unlock_fails": self._unlock_fails.value(),
            # Пороги [locks] — тем же PUT /api/settings (бэкенд клампит сам).
            "lock_fails_tcp": self._lock_fails_tcp.value(),
            "lock_fails_udp": self._lock_fails_udp.value(),
            # Секция [priors] — расширение /api/settings.
            "priors_enabled": self._priors_enabled.isChecked(),
            "priors_park_after_fails": self._priors_park_fails.value(),
            "priors_park_hours": self._priors_park_hours.value(),
        }
        # Секция [probes] — отдельный маршрут /api/probes/config.
        probes_cfg = {
            "enabled": self._probes_enabled.isChecked(),
            "interval_sec": self._probes_interval.value(),
            "concurrency": self._probes_concurrency.value(),
            "timeout_sec": self._probes_timeout.value(),
            "max_targets": self._probes_max_targets.value(),
        }
        self._save_btn.setEnabled(False)
        self._save_state = {"saved": 0, "failed": 0, "total": 2}
        self._save_errors = []
        self._call(
            lambda: get_service().settings_update(patch),
            lambda _result: self._on_saved("settings"),
            lambda text: self._on_save_error("settings", text),
        )
        self._call(
            lambda: get_service().probes_config_update(probes_cfg),
            lambda _result: self._on_saved("probes"),
            lambda text: self._on_save_error("probes", text),
        )

    def _on_saved(self, source: str) -> None:
        """Ветка сохранения прошла (settings или probes)."""
        self._save_state["saved"] += 1
        self._finish_save(source)

    def _on_save_error(self, source: str, text: str) -> None:
        """Ветка сохранения упала: запоминаем ошибку, показываем инлайн."""
        self._save_state["failed"] += 1
        self._save_errors.append(f"[{source}] {_first_line(text)}")
        self._status.setText("⚠ " + self._save_errors[-1])
        self._finish_save(source)

    def _finish_save(self, _source: str) -> None:
        """Когда обе ветки завершены — итоговый тост (паритет saved===N из js)."""
        state = self._save_state
        if state["saved"] + state["failed"] < state["total"]:
            return
        self._save_btn.setEnabled(True)
        if state["failed"] == 0:
            self._status.setText(
                "Настройки сохранены (пороги применены к живому раннеру, "
                "[probes] — через /api/probes/config)"
            )
        elif state["saved"] > 0:
            # В js это отдельный error-тост «Часть настроек не сохранилась»:
            # в единой статус-зоне показываем и приговор, и сами ошибки.
            self._status.setText(
                "Часть настроек не сохранилась — см. ошибку выше · " + "; ".join(self._save_errors)
            )
        else:
            # Обе ветки упали: инлайн-зона должна показать обе ошибки.
            self._status.setText("⚠ " + "; ".join(self._save_errors))

    # ---------------- зеркало / импорт / рестарт ----------------

    def _check_mirror(self) -> None:
        """GET /api/status → zapret_root + состояние зеркала движка (паритет js)."""
        self._mirror_btn.setEnabled(False)
        self._mirror_state.setText("Проверка…")

        def _done(payload: Any) -> None:
            state = _data_of(payload) or {}
            workspace = state.get("workspace") if isinstance(state.get("workspace"), dict) else {}
            if workspace:
                self._zapret_root.setText(str(workspace.get("install_root") or "—"))
            diff = workspace.get("mirror_diff")
            diff = diff if isinstance(diff, list) else []
            if workspace.get("mirror_ok") is True and not diff:
                self._mirror_state.setText("✓ Зеркало синхронизировано")
            elif diff:
                lines = "\n".join(str(item) for item in diff)
                self._mirror_state.setText(
                    f"✗ Расхождения зеркала ({len(diff)}) — будет пересинка при старте:\n{lines}"
                )
            else:
                self._mirror_state.setText("✓ Зеркало в порядке")
            self._mirror_btn.setEnabled(True)

        def _error(text: str) -> None:
            self._mirror_state.setText("")
            self._status.setText("⚠ " + _first_line(text))
            self._mirror_btn.setEnabled(True)

        self._call(lambda: get_service().status(), _done, _error)

    def _import_from_zg(self) -> None:
        """POST /api/import/zapretgui — разовый импорт обучения (destructive → confirm)."""
        ok = _confirm(
            self,
            "Импорт из zapretgui?",
            "Данные обучения (локи, блокировки, история, whitelist) будут заменены "
            "текущими данными zapretgui. Установка читается только для чтения. "
            "Рекомендуется сначала сделать бэкап.",
            "⬇ Импортировать",
        )
        if not ok:
            return
        self._import_zg_btn.setEnabled(False)

        def _done(result: Any) -> None:
            data = _data_of(result) or {}
            imported = data.get("imported", result.get("imported") if isinstance(result, dict) else None)
            dumped = json.dumps(imported, ensure_ascii=False) if imported is not None else "ok"
            self._status.setText(f"Импорт завершён: {dumped}")
            self._import_zg_btn.setEnabled(True)

        def _error(text: str) -> None:
            self._status.setText("⚠ " + _first_line(text))
            self._import_zg_btn.setEnabled(True)

        self._call(lambda: get_service().import_zapretgui(), _done, _error)

    def _restart_engine(self) -> None:
        """POST /api/engine/restart — рестарт живого движка (destructive → confirm)."""
        ok = _confirm(self, "Рестарт движка?", RESTART_WARNING, "🔁 Рестарт")
        if not ok:
            return
        self._restart_btn.setEnabled(False)

        def _done(_result: Any) -> None:
            self._status.setText("Движок перезапускается")
            self._restart_btn.setEnabled(True)

        def _error(text: str) -> None:
            self._status.setText("⚠ " + _first_line(text))
            self._restart_btn.setEnabled(True)

        self._call(lambda: get_service().engine_restart(), _done, _error)


def create_page(bridge: Any, call_service: Callable[..., None]) -> QWidget:
    """Точка стыка фундамента: строит страницу «Настройки»."""
    return _SettingsPage(bridge, call_service)
