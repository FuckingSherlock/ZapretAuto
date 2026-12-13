"""Путевой провайдер оркестратора (замена config.runtime_layout из zapretgui).

Ключевое отличие от донора: winws2 запускается из ЗЕРКАЛА ``data/engine``,
структура которого повторяет установку (exe/, lua/, bin/, windivert.filter/),
а read-only установка по ``zapret_root`` (дефолт ``_runtime/engine``) только
читается — синка зеркала в ``orch.infra.engine_workspace``.

Совместимость с core (copy-out из zapretgui):
- имена донорских констант ``ENGINE_WINWS2`` / ``EXE_NAME_WINWS2``;
- свойства донорского ApplicationPaths: ``root``, ``exe_dir``, ``lua_dir``,
  ``bin_dir``, ``logs_dir``, ``user_lua_dir``, ``lists_dir`` — но все они
  указывают в зеркало, движок пишет только в ``user/…`` зеркала;
- ``get_lists_dir()`` (str) — аналог lists/core/paths.py;
- ``ApplicationPaths`` = Layout (from_root(str)) и синглтон
  ``APPLICATION_PATHS``, конфигурируемый in-place через ``activate()``:
  runner держит ссылку на объект, поэтому activate обязана мутировать
  существующий инстанс, а не подменять его.
"""

from __future__ import annotations

from pathlib import Path

from orch.infra import config as _config

# Имена из settings.mode донора (контракт core).
ENGINE_WINWS2 = "winws2"
EXE_NAME_WINWS2 = "winws2.exe"

EXE_DIR_NAME = "exe"
LUA_DIR_NAME = "lua"
BIN_DIR_NAME = "bin"
WINDIVERT_FILTER_DIR_NAME = "windivert.filter"
LISTS_DIR_NAME = "lists"
USER_DIR_NAME = "user"
ENGINE_DIR_NAME = "engine"
LOGS_DIR_NAME = "logs"
WINWS2_STATE_DIR_NAME = "winws2"


class Layout:
    """Все пути приложения, вычисленные из zapret_root и data/ проекта.

    ``data_root`` (по умолчанию ``<project>/data``) не меняется после старта;
    ``zapret_root`` может быть переконфигурирован через ``activate()``.
    """

    def __init__(self, zapret_root: str | Path | None = None, data_root: str | Path | None = None) -> None:
        if zapret_root is None:
            zapret_root = _config.get_config().zapret_root
        self._install_root = Path(str(zapret_root))
        self._data_root = Path(data_root) if data_root is not None else _config.data_dir()

    # ── конфигурирование ────────────────────────────────────────────────────

    def configure(
        self,
        *,
        zapret_root: str | Path | None = None,
        data_root: str | Path | None = None,
    ) -> "Layout":
        """Переконфигурирует ІНСТАНС in-place (обязателен для activate-синглтона)."""
        if zapret_root is not None:
            self._install_root = Path(str(zapret_root))
        if data_root is not None:
            self._data_root = Path(data_root)
        return self

    @classmethod
    def from_root(cls, zapret_root: str | Path | None = None, data_root: str | Path | None = None) -> "Layout":
        """Донорская сигнатура ApplicationPaths.from_root(zapret_path)."""
        return cls(zapret_root=zapret_root, data_root=data_root)

    # ── data-корень приложения ──────────────────────────────────────────────

    @property
    def data_root(self) -> Path:
        """Каталог собственного хранилища приложения (data/ проекта)."""
        return self._data_root

    @property
    def engine_dir(self) -> Path:
        """Зеркало движка: сюда синкается поставка и пишет оркестратор."""
        return self._data_root / ENGINE_DIR_NAME

    # ── сторона зеркала (здесь работает winws2 и оркестратор) ────────────────

    @property
    def root(self) -> Path:
        """Донорское имя: корень запуска движка = зеркало data/engine."""
        return self.engine_dir

    @property
    def exe_dir(self) -> Path:
        return self.engine_dir / EXE_DIR_NAME

    @property
    def exe_winws2(self) -> Path:
        """Исполняемый файл зеркала: оркестратор спавнит именно его."""
        return self.exe_dir / EXE_NAME_WINWS2

    @property
    def lua_dir(self) -> Path:
        """lua/ зеркала: статическая поставка (circular-config.txt и т.п.)."""
        return self.engine_dir / LUA_DIR_NAME

    @property
    def bin_dir(self) -> Path:
        return self.engine_dir / BIN_DIR_NAME

    @property
    def windivert_filter_dir(self) -> Path:
        return self.engine_dir / WINDIVERT_FILTER_DIR_NAME

    @property
    def user_dir(self) -> Path:
        """user/ зеркала: всё, что оркестратор пишет в месте движка."""
        return self.engine_dir / USER_DIR_NAME

    @property
    def user_lua_dir(self) -> Path:
        """Рантайм-файлы оркестратора (runtime-config, learned-lua, whitelist)."""
        return self.user_dir / LUA_DIR_NAME

    @property
    def user_logs_dir(self) -> Path:
        return self.user_dir / LOGS_DIR_NAME

    @property
    def logs_dir(self) -> Path:
        """Донорское имя путей движковых логов оркестратора."""
        return self.user_logs_dir

    @property
    def user_winws2_dir(self) -> Path:
        """Память движка (стратегии): параметр --writable у winws2."""
        return self.user_dir / WINWS2_STATE_DIR_NAME

    @property
    def writable_dir(self) -> Path:
        """Пользовательская запись движка (--writable=user/winws2)."""
        return self.user_winws2_dir

    # ── списки ───────────────────────────────────────────────────────────────

    @property
    def engine_lists_dir(self) -> Path:
        """Наш каталог списков: сюда workflow-ы пишут итоговые <имя>.txt."""
        return self._data_root / LISTS_DIR_NAME

    @property
    def lists_dir(self) -> Path:
        """Донорское имя нашего (writable) каталога списков."""
        return self.engine_lists_dir

    @property
    def lists_user_dir(self) -> Path:
        """Пользовательские правки списков (lists/user), пишем тоже мы."""
        return self.engine_lists_dir / USER_DIR_NAME

    @property
    def install_lists_dir(self) -> Path:
        """Поставляемые списки установки — только чтение (метки UDP-подсетей)."""
        return self._install_root / LISTS_DIR_NAME

    @property
    def install_lists_base_dir(self) -> Path:
        """Поставляемые базовые списки (lists/base), только чтение."""
        return self.install_lists_dir / "base"

    # ── сторона установки (read-only: не модифицировать НИКОГДА) ─────────────

    @property
    def install_root(self) -> Path:
        """Корень установки Zapret (zapret_root из config.toml); только чтение."""
        return self._install_root

    @property
    def install_exe_dir(self) -> Path:
        return self._install_root / EXE_DIR_NAME

    @property
    def install_exe_winws2(self) -> Path:
        return self.install_exe_dir / EXE_NAME_WINWS2

    @property
    def install_lua_dir(self) -> Path:
        return self._install_root / LUA_DIR_NAME

    @property
    def install_bin_dir(self) -> Path:
        return self._install_root / BIN_DIR_NAME

    @property
    def install_windivert_filter_dir(self) -> Path:
        return self._install_root / WINDIVERT_FILTER_DIR_NAME

    def __repr__(self) -> str:  # pragma: no cover — диагностика
        return f"Layout(install_root={str(self._install_root)!r}, data_root={str(self._data_root)!r})"


# Донорские имена для core (контракт copy-out из zapretgui).
ApplicationPaths = Layout

# Синглтон провайдера путей. Активируется в app.main() через activate();
# все импортеры держат ссылку именно на этот объект.
APPLICATION_PATHS = Layout()


def activate(zapret_root: str | Path | None = None, data_root: str | Path | None = None) -> Layout:
    """Конфигурирует синглтон APPLICATION_PATHS in-place и возвращает его."""
    return APPLICATION_PATHS.configure(zapret_root=zapret_root, data_root=data_root)


def get_layout() -> Layout:
    """Текущий синглтон путей (для service-слоя и engine_workspace)."""
    return APPLICATION_PATHS


def get_lists_dir() -> str:
    """Аналог lists get_lists_dir() донора: наш каталог списков как str."""
    return str(APPLICATION_PATHS.lists_dir)


def get_lists_base_dir() -> str:
    return str(APPLICATION_PATHS.install_lists_base_dir)


def get_lists_user_dir() -> str:
    return str(APPLICATION_PATHS.lists_user_dir)


__all__ = [
    "APPLICATION_PATHS",
    "ApplicationPaths",
    "BIN_DIR_NAME",
    "ENGINE_WINWS2",
    "EXE_DIR_NAME",
    "EXE_NAME_WINWS2",
    "Layout",
    "LISTS_DIR_NAME",
    "LUA_DIR_NAME",
    "LOGS_DIR_NAME",
    "USER_DIR_NAME",
    "WINDIVERT_FILTER_DIR_NAME",
    "WINWS2_STATE_DIR_NAME",
    "activate",
    "get_lists_base_dir",
    "get_lists_dir",
    "get_lists_user_dir",
    "get_layout",
]
