# -*- coding: utf-8 -*-
"""QThreadPool-воркеры: единственный канал UI -> get_service().

Контракт стыка (qtui/pages/__init__.py):

    call_service(op, on_done, on_error) -> None

- ``op`` — callable без аргументов (лямбда/связанный метод сервиса),
  выполняется в воркере глобального QThreadPool;
- ``on_done(result)`` / ``on_error(traceback_str)`` гарантированно приходят
  в UI-потоке: relay-сигнал эмитится из треда пула, а слоты ServiceCaller
  живут в UI-потоке -> AutoConnection даёт queued-доставку;
- ``on_error`` получает ПОЛНУЮ строку traceback (диагностику не прорежать).

Прямые вызовы get_service() из UI-потока запрещены проектной архитектурой:
engine start/stop блокируется секундами, чтение хвостов лога — до мегабайта
с диска. Подходит и для чтений, и для мутаций — это единственный канал
страниц к сервису.

Реализация без гонок на время жизни объектов: воркер не владеет QObject'ом
сигналов (иначе autoDelete пула + GC могли бы убить relay до доставки
queued-события). Общий relay живёт в ServiceCaller, созданном в UI-потоке;
воркер передаёт свой id вместе с результатом, ServiceCaller снимает колбэки
из реестра и зовёт их в UI-потоке.
"""
from __future__ import annotations

import traceback
from typing import Any, Callable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

# Сигнатуры колбэков контракта.
Op = Callable[[], Any]
DoneCallback = Callable[[Any], None]
ErrorCallback = Callable[[str], None]


class _WorkerSignals(QObject):
    """Relay воркеров: (id, payload) / (id, traceback-строка).

    Объект создаётся в UI-потоке (в ServiceCaller) и живёт столько же,
    сколько call_service: queued-события никогда не теряют получателя.
    """

    done = Signal(int, object)
    failed = Signal(int, str)


class ServiceWorker(QRunnable):
    """Обёртка op: запуск в QThreadPool, результат/ошибка — сигналом relay."""

    def __init__(self, op: Op, relay: _WorkerSignals, worker_id: int) -> None:
        super().__init__()
        self._op = op
        self._relay = relay
        self._worker_id = worker_id

    def run(self) -> None:
        try:
            result = self._op()
        except Exception:
            # Трейсбек целиком: on_error показывает его в статусе страницы.
            self._relay.failed.emit(self._worker_id, traceback.format_exc())
        else:
            self._relay.done.emit(self._worker_id, result)


class ServiceCaller(QObject):
    """Точка «op в пуле, колбэки в UI-потоке»; живёт в UI-потоке."""

    def __init__(self, pool: QThreadPool | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pool = pool if pool is not None else QThreadPool.globalInstance()
        self._relay = _WorkerSignals()
        self._relay.done.connect(self._on_done)
        self._relay.failed.connect(self._on_failed)
        # Реестр «id -> (on_done, on_error)»: чистится при доставке.
        self._callbacks: dict[int, tuple[DoneCallback, ErrorCallback]] = {}
        self._next_id = 0

    def call_service(
        self,
        op: Op,
        on_done: DoneCallback,
        on_error: ErrorCallback,
    ) -> None:
        """Ставит op в пул; ровно один из колбэков придёт в UI-потоке."""
        self._next_id += 1
        worker_id = self._next_id
        self._callbacks[worker_id] = (on_done, on_error)
        self._pool.start(ServiceWorker(op, self._relay, worker_id))

    def _on_done(self, worker_id: int, payload: Any) -> None:
        pair = self._callbacks.pop(worker_id, None)
        if pair is not None:
            pair[0](payload)

    def _on_failed(self, worker_id: int, tb: str) -> None:
        pair = self._callbacks.pop(worker_id, None)
        if pair is not None:
            pair[1](tb)


def make_call_service(
    pool: QThreadPool | None = None,
) -> Callable[[Op, DoneCallback, ErrorCallback], None]:
    """Фабрика call_service(op, on_done, on_error) на глобальном пуле Qt.

    Возвращённый callable держит ссылку на ServiceCaller — relay живёт,
    пока жив call_service (передан страницам/используется в run_gui).
    """
    caller = ServiceCaller(pool)
    return caller.call_service
