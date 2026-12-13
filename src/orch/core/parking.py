"""Парковка мёртвых целей (задача 3e из docs/probes-and-priors.md): ``core/parking.py``.

``ParkManager`` ведёт в секции ``SECTION_PARKED`` счётчик подряд FAIL без успеха
по цели: ``{target: {"askey", "fails", "until", "parked_at"}}``.

- ``note_result(askey, target, ok)`` — ok=True сбрасывает счётчик (и снимает парковку,
  если была); ok=False увеличивает счётчик, при ``fails >= priors_park_after_fails``
  цель паркуется: ``until = now + priors_park_hours*3600`` и все стратегии ``1..N``
  уходят в blocked для target (через ``BlockedStrategiesManager`` из фасада
  ``core.commands.create_loaded_blocked_manager``; N — из renumber-конфига установки
  или из storage-истории/locked, см. ``_strategy_count``);
- ``list_parked()`` — активные (``until > now``) + истёкшие парковки;
- ``tick()`` — авто-unpark по истечении ``until``: снимает blocked-стратегии и удаляет
  запись (периодический вызов из monitor-потока сервиса, раз в ~60 с);
- ``unpark(target)`` — ручной unpark (API).

Записи со ``until == 0`` — это просто накопленный счётчик fails (цель ещё не в парковке),
в ``list_parked()`` не попадают. Менеджер никогда не падает: все исключения ловятся
и логируются.
"""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import Any

from orch.infra import config as _config
from orch.infra import storage
from orch.infra.logger import log

_STRATEGY_NUM_RE = re.compile(r":strategy=(\d+)")


class ParkManager:
    """Счётчик FAIL -> парковка цели (все стратегии в blocked) -> авто-unpark по until."""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    # ==================== секция parked ====================

    def _read_section(self) -> dict[str, Any]:
        data = storage.get_json_section(storage.SECTION_PARKED, {})
        return data if isinstance(data, dict) else {}

    def _write_section(self, data: dict[str, Any]) -> None:
        storage.set_json_section(storage.SECTION_PARKED, data)

    @staticmethod
    def _norm_target(target: Any) -> str:
        return str(target or "").strip().lower().rstrip(".")

    # ==================== основной счётчик ====================

    def note_result(self, askey: str, target: str, ok: bool) -> None:
        """Фиксирует результат по цели: успех сбрасывает счётчик/unpark, fail копит.

        При достижении порога ``priors_park_after_fails`` подряд FAIL — park.
        """
        try:
            cfg = _config.get_config()
            if not cfg.priors_enabled:
                return
            target = self._norm_target(target)
            if not target:
                return
            askey = str(askey or "tls").strip().lower()
            with self._lock:
                section = self._read_section()
                entry = section.get(target)
                if ok:
                    if isinstance(entry, dict):
                        if float(entry.get("until") or 0) > 0:
                            self._unpark_locked(target, entry)
                            section = self._read_section()
                        section.pop(target, None)
                        self._write_section(section)
                    return
                if not isinstance(entry, dict):
                    entry = {"askey": askey, "fails": 0, "until": 0, "parked_at": 0}
                if askey:
                    entry["askey"] = askey
                entry["fails"] = int(entry.get("fails") or 0) + 1
                if (
                    int(entry["fails"]) >= int(cfg.priors_park_after_fails)
                    and float(entry.get("until") or 0) <= 0
                ):
                    self._park_locked(target, entry, cfg)
                section[target] = entry
                self._write_section(section)
        except Exception as exc:
            log(f"ParkManager.note_result({askey}, {target}, {ok}) не отработал: {exc}", "ERROR")

    # ==================== park / unpark ====================

    def _park_locked(self, target: str, entry: dict[str, Any], cfg: Any) -> None:
        """Паркует цель: until = now + park_hours*3600, все стратегии 1..N в blocked."""
        until = time.time() + float(cfg.priors_park_hours) * 3600
        entry["until"] = until
        entry["parked_at"] = time.time()
        askey = str(entry.get("askey") or "tls")
        count = self._strategy_count(target)
        self._block_all(target, askey, count)
        log(
            f"ParkManager: цель {target} [{askey.upper()}] запаркована до "
            f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(until))} "
            f"(fails={entry.get('fails')}, strategies 1..{count} blocked)",
            "WARNING",
        )

    def _unpark_locked(self, target: str, entry: dict[str, Any]) -> None:
        """Снимает парковку: убирает blocked-стратегии 1..N и запись о парковке."""
        askey = str(entry.get("askey") or "tls")
        count = self._strategy_count(target)
        self._unblock_all(target, askey, count)
        log(f"ParkManager: парковка {target} [{askey.upper()}] снята (unpark)", "INFO")

    def _block_all(self, target: str, askey: str, count: int) -> None:
        try:
            from orch.core.commands import create_loaded_blocked_manager

            manager = create_loaded_blocked_manager()
            for strategy in range(1, max(1, count) + 1):
                try:
                    manager.block(target, strategy, askey=askey, user_block=True)
                except Exception as exc:
                    log(f"ParkManager: block {target} s{strategy} не отработал: {exc}", "DEBUG")
            try:
                manager.save()
            except Exception:
                pass
        except Exception as exc:
            log(f"ParkManager: не удалось заблокировать стратегии для {target}: {exc}", "ERROR")

    def _unblock_all(self, target: str, askey: str, count: int) -> None:
        try:
            from orch.core.commands import create_loaded_blocked_manager

            manager = create_loaded_blocked_manager()
            for strategy in range(1, max(1, count) + 1):
                try:
                    manager.unblock(target, strategy, askey=askey)
                except Exception as exc:
                    log(f"ParkManager: unblock {target} s{strategy} не отработал: {exc}", "DEBUG")
            try:
                manager.save()
            except Exception:
                pass
        except Exception as exc:
            log(f"ParkManager: не удалось разблокировать стратегии для {target}: {exc}", "ERROR")

    def _strategy_count(self, target: str) -> int:
        """N = максимальный номер стратегии: renumber-конфиг установки (read-only) или storage-история."""
        numbers: set[int] = set()
        try:
            cfg = _config.get_config()
            config_file = Path(str(cfg.zapret_root)) / "lua" / "circular-config.txt"
            if config_file.is_file():
                from orch.core.strategy_numbering import renumber_circular_strategies

                text = config_file.read_text(encoding="utf-8", errors="replace")
                numbers.update(int(match) for match in _STRATEGY_NUM_RE.findall(renumber_circular_strategies(text)))
        except Exception:
            pass
        try:
            history = storage.get_orchestra_history() or {}
            for strategies in history.values():
                if not isinstance(strategies, dict):
                    continue
                for strategy_key in strategies:
                    try:
                        numbers.add(int(str(strategy_key)))
                    except (TypeError, ValueError):
                        continue
        except Exception:
            pass
        try:
            for askey in storage.ORCHESTRA_ASKEYS:
                for strategy in (storage.get_orchestra_locked_map(askey) or {}).values():
                    try:
                        numbers.add(int(strategy))
                    except (TypeError, ValueError):
                        continue
                for strategies in (storage.get_orchestra_user_blocked(askey) or {}).values():
                    for strategy in strategies or ():
                        try:
                            numbers.add(int(strategy))
                        except (TypeError, ValueError):
                            continue
        except Exception:
            pass
        return max(numbers) if numbers else 1

    # ==================== публичный API ====================

    def list_parked(self) -> dict[str, dict[str, Any]]:
        """Активные (until > now) + истёкшие парковки: {"active": {...}, "expired": {...}}."""
        now = time.time()
        active: dict[str, Any] = {}
        expired: dict[str, Any] = {}
        try:
            with self._lock:
                section = self._read_section()
            for target, entry in section.items():
                if not isinstance(entry, dict):
                    continue
                until = float(entry.get("until") or 0)
                if until <= 0:
                    continue  # накопленный счётчик, цель не в парковке
                if until > now:
                    active[str(target)] = dict(entry)
                else:
                    expired[str(target)] = dict(entry)
        except Exception as exc:
            log(f"ParkManager.list_parked не отработал: {exc}", "ERROR")
        return {"active": active, "expired": expired}

    def unpark(self, target: str) -> bool:
        """Ручной unpark: снимает blocked-стратегии и удаляет запись. True если запись была."""
        target = self._norm_target(target)
        if not target:
            return False
        try:
            with self._lock:
                section = self._read_section()
                entry = section.get(target)
                if not isinstance(entry, dict):
                    return False
                self._unpark_locked(target, entry)
                section = self._read_section()
                section.pop(target, None)
                self._write_section(section)
            return True
        except Exception as exc:
            log(f"ParkManager.unpark({target}) не отработал: {exc}", "ERROR")
            return False

    def tick(self) -> int:
        """Авто-unpark по истечении until (периодический вызов из monitor сервиса). Возвращает число снятых."""
        now = time.time()
        unparked = 0
        try:
            with self._lock:
                section = self._read_section()
                expired = [
                    (str(target), entry)
                    for target, entry in section.items()
                    if isinstance(entry, dict) and 0 < float(entry.get("until") or 0) <= now
                ]
                for target, entry in expired:
                    self._unpark_locked(target, entry)
                    section = self._read_section()
                    section.pop(target, None)
                    unparked += 1
                if unparked:
                    self._write_section(section)
        except Exception as exc:
            log(f"ParkManager.tick не отработал: {exc}", "ERROR")
        return unparked


__all__ = ["ParkManager"]
