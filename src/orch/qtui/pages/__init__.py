"""Реестр страниц Qt-GUI — единственная точка стыка фундамента и страниц.

Фундамент (orch.qtui.window) вызывает build_pages(bridge, call_service) и
добавляет возвращённые (title, widget) в sidebar + QStackedWidget. Каждая
страница — модуль с def create_page(bridge, call_service) -> QWidget.

Модуль, которого ещё нет (ImportError), пропускается: каркас жив и с
частичным набором страниц. ЭТОТ ФАЙЛ РЕДАКТИРОВАТЬ НЕЛЬЗЯ — имена модулей
закреплены, каждый агент страниц реализует только свой модуль.

Контракт (пин, общий для фундамента и страниц):

- bridge: QObject с сигналами (payload — dict):
    status(dict), log(dict), error(dict), lock(dict), unlock(dict),
    probe_result(dict), probe_cycle(dict), direct_ok(dict)
  Страницы НЕ импортируют класс bridge — работают с переданным объектом
  (duck typing); в тестах страницы делают собственный QObject-фейк с теми
  же сигналами.

- call_service(op: Callable[[], object],
               on_done: Callable[[object], None],
               on_error: Callable[[str], None]) -> None
  op выполняется в QThreadPool-воркере; on_done/on_error гарантированно
  приходят в UI-потоке; on_error получает строку с traceback. ВСЕ вызовы
  сервиса (мутации и чтения) — только через call_service, никогда напрямую
  из UI-потока: engine start/stop блокируется секундами, чтение хвостов
  лога — до мегабайта с диска.
"""
from __future__ import annotations

from typing import Any, Callable

PageFactory = Callable[[Any, Any], Any]  # (bridge, call_service) -> QWidget

# (title для sidebar, модуль). Порядок = порядок навигации.
_REGISTRY: list[tuple[str, str]] = [
    ("Оркестратор", "orch.qtui.pages.orchestrator"),
    ("Лог", "orch.qtui.pages.logs"),
    ("Рейтинги", "orch.qtui.pages.ratings"),
    ("Заблокированные", "orch.qtui.pages.blocked"),
    ("Locked", "orch.qtui.pages.locked"),
    ("Стратегии", "orch.qtui.pages.strategies"),
    ("Whitelist", "orch.qtui.pages.whitelist"),
    ("Настройки", "orch.qtui.pages.settings"),
    ("Пробы", "orch.qtui.pages.probes"),
    ("Процессы", "orch.qtui.pages.processes"),
]


def build_pages(bridge: Any, call_service: Callable[..., None]) -> list[tuple[str, Any]]:
    """Собирает все доступные страницы: [(title, QWidget), ...]."""
    pages: list[tuple[str, Any]] = []
    for title, module_name in _REGISTRY:
        try:
            module = __import__(module_name, fromlist=["create_page"])
        except ImportError:
            continue
        pages.append((title, module.create_page(bridge, call_service)))
    return pages
