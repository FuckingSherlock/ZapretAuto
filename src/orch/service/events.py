"""Шина событий сервисного слоя (для SSE /api/events).

Публикация приходит из разных потоков: reader-тред runner'а движка,
HTTP-эндпоинты (threadpool FastAPI), monitor-тред сервиса. Поэтому:

- subscribe/unsubscribe/publish потокобезопасны;
- publish обязан быть неблокирующим: reader-тред нельзя ставить в ожидание
  подписчика. При переполнении очереди выбрасываем самое старое событие —
  живой поток важнее накопленной истории.
"""
from __future__ import annotations

import queue
import threading
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class BusEvent:
    """Одно событие шины: имя SSE-канала + JSON-совместимые данные."""

    event: str
    data: dict[str, Any]


class EventBus:
    """Простая fan-out шина: каждому подписчику своя ограниченная очередь."""

    def __init__(self, maxsize: int = 500) -> None:
        self._maxsize = max(1, int(maxsize))
        self._lock = threading.RLock()
        self._subscribers: list[queue.Queue[BusEvent]] = []

    def subscribe(self) -> queue.Queue[BusEvent]:
        """Регистрирует подписчика и возвращает его очередь событий."""
        subscriber: queue.Queue[BusEvent] = queue.Queue(maxsize=self._maxsize)
        with self._lock:
            self._subscribers.append(subscriber)
        return subscriber

    def unsubscribe(self, subscriber: queue.Queue[BusEvent]) -> None:
        """Снимает подписку; повторный вызов и чужая очередь — не ошибка."""
        with self._lock:
            try:
                self._subscribers.remove(subscriber)
            except ValueError:
                pass

    def publish(self, event: str, data: dict[str, Any] | None = None) -> None:
        """Рассылает событие всем подписчикам, не блокируя вызывающий поток."""
        item = BusEvent(event=str(event), data=dict(data or {}))
        with self._lock:
            subscribers = list(self._subscribers)
        for subscriber in subscribers:
            try:
                subscriber.put_nowait(item)
            except queue.Full:
                # Переполнение: жертвуем самым старым событием подписчика,
                # чтобы publisher (reader-тред движка) не ждал никогда.
                try:
                    subscriber.get_nowait()
                    subscriber.put_nowait(item)
                except (queue.Empty, queue.Full):
                    pass

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)


# Singleton шины сервисного слоя: на неё публикует OrchestraService,
# из неё читает SSE-эндпоинт.
bus = EventBus()
