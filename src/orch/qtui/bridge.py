# -*- coding: utf-8 -*-
"""Мост EventBus -> Qt-сигналы (контракт стыка: qtui/pages/__init__.py).

Шина сервисного слоя (orch.service.events.EventBus) рассылает события из
чужих потоков: reader-тред движка, monitor-тред сервиса, threadpool FastAPI.
Подписка шины — это ограниченная queue.Queue, поэтому мост качает события
своим daemon-тредом и эмитит Qt-сигналы: получатели в UI-потоке получают
их автоматически queued-доставкой (AutoConnection: поток эмиттера != поток
приёмника). UI-поток никогда не блокируется на чтении шины.

Сигналы (payload — dict, формат как у SSE-событий):
    status, log, error, lock, unlock, probe_result, probe_cycle, direct_ok.
Неизвестное имя события шины не роняет мост: пропускается с разовым логом.
"""
from __future__ import annotations

import queue
import threading
from typing import Any

from PySide6.QtCore import QObject, Signal

# Имена событий, которые публикует сервис (service/commands.py, service/probes.py).
BUS_EVENT_NAMES: tuple[str, ...] = (
    "status",
    "log",
    "error",
    "lock",
    "unlock",
    "probe_result",
    "probe_cycle",
    "direct_ok",
)

# Пауза между попытками чтения очереди подписчика (при пустой очереди), сек.
_QUEUE_POLL_SEC = 0.5


class EventBusBridge(QObject):
    """Подписчик шины, перекладывающий BusEvent-ы в Qt-сигналы."""

    # Контракт стыка: страницы работают с этими сигналами по duck typing.
    status = Signal(dict)
    log = Signal(dict)
    error = Signal(dict)
    lock = Signal(dict)
    unlock = Signal(dict)
    probe_result = Signal(dict)
    probe_cycle = Signal(dict)
    direct_ok = Signal(dict)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._bus: Any = None
        self._queue: queue.Queue | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # Готовые bound-сигналы по имени события (кэш getattr).
        self._signals = {name: getattr(self, name) for name in BUS_EVENT_NAMES}
        # Разовые жалобы на незнакомые события шины (диагностика новых каналов).
        self._warned_unknown: set[str] = set()

    # ---- жизненный цикл ----

    def subscribe(self, bus: Any) -> None:
        """Подписывает мост на шину и запускает pump-тред; идемпотентен."""
        if self._thread is not None:
            return  # уже подписаны: одна подписка на мост
        self._bus = bus
        self._queue = bus.subscribe()
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._pump, name="orch-qt-bridge", daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        """Отписка от шины и стоп pump-треда; безопасна при повторном вызове."""
        self._stop.set()
        thread, self._thread = self._thread, None
        queue_ref, self._queue = self._queue, None
        bus, self._bus = self._bus, None
        if bus is not None and queue_ref is not None:
            try:
                bus.unsubscribe(queue_ref)
            except Exception:
                pass  # повторная отписка/чужая очередь — не ошибка (контракт шины)
        if thread is not None:
            thread.join(timeout=2.0)

    @property
    def subscribed(self) -> bool:
        """True, пока мост подписан на шину (после close() — False)."""
        return self._thread is not None

    # ---- pump ----

    def _pump(self) -> None:
        """Daemon-тред: очередь подписчика -> emit сигнала (queued в UI)."""
        while not self._stop.is_set():
            queue_ref = self._queue
            if queue_ref is None:  # close() между итерациями
                return
            try:
                event = queue_ref.get(timeout=_QUEUE_POLL_SEC)
            except queue.Empty:
                continue
            except Exception as exc:
                # Очередь умереть не может, но pump не имеет права падать молча.
                if not self._stop.is_set():
                    import sys

                    print(f"[qtui-bridge] pump: чтение очереди упало: {exc!r}", file=sys.stderr, flush=True)
                continue
            signal = self._signals.get(event.event)
            if signal is None:
                self._warn_unknown(event.event)
                continue
            signal.emit(dict(event.data))

    def _warn_unknown(self, name: str) -> None:
        """Разовый лог про событие шины без сигнала в мосте."""
        if name in self._warned_unknown:
            return
        self._warned_unknown.add(name)
        import sys

        print(
            f"[qtui-bridge] событие шины '{name}' без Qt-сигнала — пропущено "
            f"(известные: {', '.join(BUS_EVENT_NAMES)})",
            file=sys.stderr,
            flush=True,
        )
