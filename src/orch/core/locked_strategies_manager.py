# orchestra/locked_strategies_manager.py
"""
Менеджер залоченных (зафиксированных) стратегий.

Залоченные стратегии - это стратегии, которые уже найдены оркестратором и работают для домена.
После успешного обучения (3 успеха подряд) стратегия "лочится" и используется постоянно.

Хранит стратегии по 9 askey профилям:
- tls: HTTPS/TLS трафик (TCP 443)
- http: HTTP трафик (TCP 80)
- quic: QUIC/UDP трафик (UDP 443)
- discord: Discord Voice (UDP 50000-65535)
- wireguard: WireGuard VPN (UDP 51820)
- mtproto: Telegram MTProto (TCP 443, 5222)
- dns: DNS запросы (UDP 53)
- stun: STUN протокол (UDP 3478, 19302)
- unknown: неизвестные UDP протоколы

История: статистика успехов/неудач для каждой стратегии
"""

import atexit
import json
import threading
import time
import weakref
from contextlib import ExitStack
from typing import Dict, Optional, Callable, Set, List, Tuple

from orch.infra.logger import log

from orch.infra.storage import (
    reset_orchestra_learning,
    get_orchestra_history,
    get_orchestra_locked_map,
    get_orchestra_user_locked,
    remove_orchestra_history_target,
    remove_orchestra_locked_target,
    remove_orchestra_user_locked,
    set_orchestra_history,
    set_orchestra_history_for_targets,
    set_orchestra_locked_state,
    set_orchestra_locked_strategy,
    set_orchestra_user_locked,
)
from orch.core.ignored_targets import is_orchestra_ignored_target


# Как часто накопленная история SUCCESS/FAIL пишется в settings.sqlite3.
# Каждая запись перечитывает и копирует весь документ настроек, поэтому
# писать на каждое событие winws2 слишком дорого по памяти и диску.
HISTORY_FLUSH_INTERVAL_SECONDS = 10.0

# Максимальная задержка отложенной записи save() в settings.sqlite3.
# Каждая запись — полная перезапись JSON-документа секции (BEGIN IMMEDIATE),
# поэтому при churn-шторме (сотни FAIL/мин из reader-треда движка)
# синхронный save() на каждое событие блокировал бы reader и грозил
# переполнением stdout-буфера движка. save() лишь помечает состояние
# dirty, а фоновый поток пишет не реже чем раз в этот интервал.
SAVE_COALESCE_INTERVAL_SECONDS = 2.0


def _flush_manager_at_exit(manager_ref) -> None:
    """atexit-хук: дожимает отложенный save() при выходе из процесса (weakref, чтобы не держать менеджер)."""
    manager = manager_ref() if callable(manager_ref) else None
    if manager is not None:
        try:
            manager.flush()
        except Exception:
            pass


# Все живые менеджеры (weak-ссылки: GC не мешаем). Нужен для
# close_all_managers() — гарантированного flush+close при выбрасывании
# окружения (тестовый conftest) или остановке сервиса.
_LIVE_MANAGERS = weakref.WeakSet()


def close_all_managers() -> None:
    """Закрывает все живые LockedStrategiesManager (flush + close каждому).

    Точка вызова — teardown тестового окружения (tests/conftest.py) ДО
    выбрасывания временной базы: каждый менеджер успевает долить pending
    в ещё ТЕКУЩУЮ базу, а его фоновый поток записи останавливается. Без
    этого брошенный (discarded) менеджер с dirty-флагом через ≤2 c писал
    бы устаревший снапшот в базу уже следующего теста/раннера (чужие локи
    в чужом тесте). Ошибки отдельных менеджеров глотаются с логом:
    закрытие не должно падать из-за одного сломанного менеджера.
    """
    for manager in list(_LIVE_MANAGERS):
        try:
            manager.close()
        except Exception as e:
            log(f"close_all_managers: не удалось закрыть менеджер: {e}", "WARNING")


def _save_loop_proc(manager_ref, wakeup) -> None:
    """Фоновый цикл записи; НЕ держит strong ref на менеджер.

    Поток получает weakref.ref(manager) вместо bound method: раньше
    ``target=self._save_loop`` удерживал менеджер от GC, пока жив поток
    (вечность), и discarded-менеджер продолжал писать устаревший снапшот
    в текущую на тот момент базу. Менеджер умер (ref() is None) или
    закрыт (_closed) — цикл выходит БЕЗ записи: отложенное состояние
    умершего менеджера сознательно не дожимается фоновым потоком,
    немедленную запись на остановке делает flush() у вызывающей стороны
    (stop раннера / shutdown сервиса / close()).
    """
    while True:
        # Strong ref сбрасывается ДО ожидания: иначе менеджер оставался бы
        # не-GC-аемым ещё до 2 c после последней записи.
        manager = None
        wakeup.wait(SAVE_COALESCE_INTERVAL_SECONDS)
        wakeup.clear()
        manager = manager_ref() if callable(manager_ref) else None
        if manager is None or manager._closed:
            return
        try:
            manager._flush_locked_state()
        except Exception as e:
            log(f"Фоновая запись залоченных стратегий: {e}", "ERROR")

# Сколько целей держать в истории. Для UDP целью бывает сырой IP, поэтому
# без предела история росла бы с каждым новым адресом. При переполнении
# выбрасываются давно не встречавшиеся цели (кроме закреплённых) с запасом
# в 10%, чтобы чистка не шла на каждом событии.
MAX_HISTORY_TARGETS = 3000

# Все 9 askey профилей
ASKEY_ALL = ["tls", "http", "quic", "discord", "wireguard", "mtproto", "dns", "stun", "unknown"]

# TCP профили (используют hostname)
TCP_ASKEYS = ["tls", "http", "mtproto"]

# UDP профили (используют IP или hostname)
UDP_ASKEYS = ["quic", "discord", "wireguard", "dns", "stun", "unknown"]

# Единая таблица имён профилей оркестратора.
PROTO_TO_ASKEY = {
    "tls": "tls",
    "http": "http",
    "udp": "quic",
    "unknown": "unknown",
    "quic": "quic",
    "discord": "discord",
    "wireguard": "wireguard",
    "mtproto": "mtproto",
    "dns": "dns",
    "stun": "stun",
}

class LockedStrategiesManager:
    """
    Менеджер залоченных (зафиксированных) стратегий.

    Управляет списком стратегий, которые успешно работают для определённых доменов.
    После обучения стратегия лочится и используется постоянно, пока не будет разлочена.

    Использует унифицированную структуру по 9 askey профилям.
    """

    def __init__(self, blocked_manager=None):
        """
        Args:
            blocked_manager: BlockedStrategiesManager для проверки заблокированных стратегий
        """
        # Унифицированный словарь залоченных стратегий по askey: {askey: {hostname: strategy}}
        self.locked_by_askey: Dict[str, Dict[str, int]] = {askey: {} for askey in ASKEY_ALL}

        # Унифицированный словарь user locks по askey: {askey: set(hostname)}
        self.user_locked_by_askey: Dict[str, Set[str]] = {askey: set() for askey in ASKEY_ALL}

        # История стратегий: {hostname: {strategy: {successes, failures}}}
        self.strategy_history: Dict[str, Dict[str, Dict[str, int]]] = {}
        # Цели, чья история изменилась после последней записи в базу.
        self._dirty_history_targets: Set[str] = set()
        self._history_flushed_at = time.monotonic()

        # Коалесинг save(): save() из reader-треда и API-потоков только помечает
        # состояние dirty и будит фоновый поток; реальную запись в SQLite
        # (полная перезапись секции orchestra) выполняет фоновый поток
        # (_save_loop_proc) либо flush().
        # _save_lock защищает флаги и запуск потока, _save_write_lock сериализует
        # сами записи (фоновый поток vs flush() из другого потока). Инвариант
        # порядка захвата: _save_write_lock -> _save_lock, никогда наоборот —
        # поэтому дедлоков между save()/flush()/clear()/load() нет.
        self._save_lock = threading.Lock()
        self._save_write_lock = threading.Lock()
        self._save_dirty = False
        self._save_wakeup = threading.Event()
        self._save_thread: Optional[threading.Thread] = None
        self._save_atexit_ref = weakref.ref(self)
        atexit.register(_flush_manager_at_exit, self._save_atexit_ref)
        # close(): после него save()/flush() — мягкие no-op, а фоновый
        # поток записи выходит при ближайшем пробуждении (без записи).
        self._closed = False
        # Регистрация в реестре живых менеджеров (weak) — для close_all_managers().
        _LIVE_MANAGERS.add(self)

        # Менеджер заблокированных стратегий (для проверки конфликтов)
        self.blocked_manager = blocked_manager

        # Callbacks
        self.output_callback: Optional[Callable[[str], None]] = None
        self.lock_callback: Optional[Callable[[str, int], None]] = None
        self.unlock_callback: Optional[Callable[[str], None]] = None

    def set_output_callback(self, callback: Callable[[str], None]):
        """Устанавливает callback для вывода сообщений в UI"""
        self.output_callback = callback

    def set_lock_callback(self, callback: Callable[[str, int], None]):
        """Устанавливает callback при LOCK стратегии"""
        self.lock_callback = callback

    def set_unlock_callback(self, callback: Callable[[str], None]):
        """Устанавливает callback при UNLOCK стратегии"""
        self.unlock_callback = callback

    def set_blocked_manager(self, blocked_manager):
        """Устанавливает менеджер заблокированных стратегий"""
        self.blocked_manager = blocked_manager

    def _normalize_askey(self, proto: str) -> str:
        """Нормализует proto/askey к стандартному askey"""
        proto = proto.lower().strip()
        return PROTO_TO_ASKEY.get(proto, proto if proto in ASKEY_ALL else "tls")

    def _is_ignored_hostname(self, hostname: str) -> bool:
        """Проверяет, запрещён ли этот хост для lock/history контура оркестратора."""
        return is_orchestra_ignored_target(hostname)

    # ==================== ЗАГРУЗКА/СОХРАНЕНИЕ ====================

    def load(self) -> Dict[str, int]:
        """
        Загружает залоченные стратегии и историю из settings.sqlite3.

        Returns:
            Словарь TLS стратегий {hostname: strategy}
        """
        # Сначала дожимаем отложенный save() в базу, чтобы перезагрузка
        # не потеряла ещё не записанное состояние. Держим _save_write_lock,
        # чтобы фоновый поток не снял снапшот поверх наполовину загруженных
        # словарей и не записал их обратно в базу.
        self.flush()
        with self._save_write_lock:
            return self._load_from_db()

    def _load_from_db(self) -> Dict[str, int]:
        # Очищаем все словари по askey БЕЗ создания новых (сохраняем ссылки!)
        for askey in ASKEY_ALL:
            self.locked_by_askey[askey].clear()
            self.user_locked_by_askey[askey].clear()

        try:
            total_loaded = 0
            total_user_locks = 0

            # Загружаем стратегии для всех 9 askey профилей
            for askey in ASKEY_ALL:
                try:
                    data = get_orchestra_locked_map(askey)
                    for hostname, strategy in data.items():
                        hostname_norm = hostname.lower()
                        if self._is_ignored_hostname(hostname_norm):
                            remove_orchestra_locked_target(askey, hostname)
                            continue
                        self.locked_by_askey[askey][hostname_norm] = int(strategy)
                    total_loaded += len(data)
                except Exception:
                    pass

                try:
                    user_data = list(get_orchestra_user_locked(askey))
                    for hostname in user_data:
                        hostname_norm = hostname.lower()
                        if self._is_ignored_hostname(hostname_norm):
                            remove_orchestra_user_locked(askey, hostname)
                            continue
                        self.user_locked_by_askey[askey].add(hostname_norm)
                    total_user_locks += len(user_data)
                except Exception:
                    pass

            if total_loaded:
                # Логируем детальную статистику
                stats = ", ".join(f"{askey.upper()}: {len(self.locked_by_askey[askey])}"
                                  for askey in ASKEY_ALL if self.locked_by_askey[askey])
                log(f"Загружено {total_loaded} стратегий ({stats}), user locks: {total_user_locks}", "INFO")

            # Очистка доменов со strategy=1 для дефолтно заблокированных
            self._clean_blocked_conflicts()

        except Exception as e:
            log(f"Ошибка загрузки стратегий из settings.sqlite3: {e}", "DEBUG")

        # Загружаем историю
        self.load_history()

        return self.locked_by_askey["tls"]

    def _clean_blocked_conflicts(self):
        """Удаляет locked стратегии которые конфликтуют с blocked"""
        if not self.blocked_manager:
            return

        from .blocked_strategies_manager import is_default_blocked_pass_domain

        blocked_cleaned = []
        conflicts_cleaned = []

        # Проходим по всем askey профилям
        for askey in ASKEY_ALL:
            target_dict = self.locked_by_askey[askey]
            user_set = self.user_locked_by_askey[askey]

            # Очистка s1 для дефолтно заблокированных доменов (только TCP профили)
            # НО: не удаляем user locks - пользователь явно залочил домен
            if askey in TCP_ASKEYS:
                for hostname, strategy in list(target_dict.items()):
                    if strategy == 1 and is_default_blocked_pass_domain(hostname):
                        if hostname not in user_set:  # Не удалять user locks!
                            blocked_cleaned.append((hostname, askey))
                            del target_dict[hostname]
                            try:
                                remove_orchestra_locked_target(askey, hostname)
                            except Exception:
                                pass

            # Очистка конфликтов: locked + blocked = удаляем lock (включая user locks!)
            # ВАЖНО: blocked имеет ПРИОРИТЕТ над user_lock
            for hostname, strategy in list(target_dict.items()):
                if self.blocked_manager.is_blocked(hostname, strategy):
                    conflicts_cleaned.append((hostname, strategy, askey.upper()))
                    del target_dict[hostname]
                    try:
                        remove_orchestra_locked_target(askey, hostname)
                    except Exception:
                        pass
                    if hostname in user_set:
                        user_set.discard(hostname)
                        try:
                            remove_orchestra_user_locked(askey, hostname)
                        except Exception:
                            pass

        if blocked_cleaned:
            sample = [f"{h}[{a}]" for h, a in blocked_cleaned[:5]]
            log(f"Очищено {len(blocked_cleaned)} доменов со strategy=1: {', '.join(sample)}{'...' if len(blocked_cleaned) > 5 else ''}", "INFO")

        if conflicts_cleaned:
            log(f"Очищено {len(conflicts_cleaned)} конфликтующих LOCK (blocked имеет приоритет):", "INFO")
            for hostname, strategy, askey_upper in conflicts_cleaned[:10]:
                log(f"  - {hostname} strategy={strategy} [{askey_upper}]", "INFO")

    def save(self):
        """Помечает залоченные стратегии как изменённые; запись в settings.sqlite3 — отложенная.

        Сигнатура не меняется, но запись теперь коалесится: вызов только ставит
        dirty-флаг и будит фоновый поток, который пишет не реже чем раз в
        SAVE_COALESCE_INTERVAL_SECONDS. Повторные save() в окне не плодят
        очередь записей — пишется один снапшот последнего состояния.
        Немедленную запись делает flush() (shutdown/stop зовут его извне).

        После close() — мягкий no-op (debug-лог, без установки dirty и без
        будильки потока): закрытый менеджер считается выброшенным, его новые
        мутации не должны попадать в базу — иначе снова возможна запись
        устаревшего снапшота в чужую базу после замены раннера/окружения.
        """
        with self._save_lock:
            if self._closed:
                log("save() на закрытом LockedStrategiesManager проигнорирован", "DEBUG")
                return
            self._save_dirty = True
            self._ensure_save_thread_locked()

    def flush(self) -> None:
        """Немедленно записывает отложенное состояние в settings.sqlite3, если оно есть.

        Идемпотентно и thread-safe: вызывается из shutdown (service.commands),
        stop раннера и atexit, возможно параллельно с фоновым потоком и из
        нескольких потоков сразу — записи сериализуются через
        _save_write_lock, поэтому двойной параллельный flush не задваивает
        запись. После возврата в базе последнее состояние на момент вызова.
        После close() — no-op (закрытый менеджер не пишет).
        """
        self._flush_locked_state()

    def close(self) -> None:
        """Закрывает менеджер: дожимает pending в ТЕКУЩУЮ базу и гасит фоновый поток.

        Порядок важен: flush() выполняется ДО установки _closed, поэтому
        отложенное состояние попадает в базу, актуальную на момент
        закрытия (правильный таргет), а не теряется и не уезжает в базу
        следующего владельца окружения. После close() любые save() и
        flush() — мягкие no-op (см. save()). Идемпотентен и thread-safe.

        Pending, возникший параллельно с close() и не успевший в его flush,
        сознательно теряется (контракт долговечности): немедленная запись
        на остановке — обязанность вызывающей стороны (stop раннера /
        shutdown сервиса зовут flush() до выбрасывания окружения).
        """
        self._flush_locked_state()
        with self._save_lock:
            self._closed = True
        # Разбудить фоновый поток, чтобы он увидел _closed и вышел сразу,
        # а не через таймаут интервала.
        self._save_wakeup.set()
        _LIVE_MANAGERS.discard(self)

    def _ensure_save_thread_locked(self) -> None:
        """Лениво запускает фоновый поток записи (вызывать под _save_lock)."""
        thread = self._save_thread
        if thread is not None and thread.is_alive():
            self._save_wakeup.set()
            return
        self._save_wakeup.clear()
        # Поток получает weakref на менеджер, а не bound method: bound method
        # удерживал менеджер от GC, пока жив поток (всегда), из-за чего
        # discarded-менеджер продолжал писать в текущую базу. См. _save_loop_proc.
        thread = threading.Thread(
            target=_save_loop_proc,
            args=(weakref.ref(self), self._save_wakeup),
            name="OrchestraLockedSave",
            daemon=True,
        )
        self._save_thread = thread
        thread.start()

    def _flush_locked_state(self) -> None:
        """Пишет один снапшот последнего dirty-состояния (single-pass).

        save() во время записи просто снова поднимет dirty — её заберёт
        фоновый поток не позже чем через SAVE_COALESCE_INTERVAL_SECONDS, а на
        shutdown/stop зовут flush() ещё раз. Single-pass, а не цикл «пока
        dirty», чтобы flush() не голодал при непрерывном churn-шторме.
        После close() — no-op: pending обязан был уйти в базу в close()
        до установки флага.
        """
        if self._closed:
            return
        with self._save_write_lock:
            with self._save_lock:
                if not self._save_dirty:
                    return
                # dirty снимаем ДО снапшота: мутация + save() между снятием
                # флага и снапшотом попадут в снапшот (мутация всегда раньше
                # save()), а поднятый заново dirty заберёт фоновый поток.
                self._save_dirty = False
            try:
                snapshot = self._snapshot_locked_state()
            except RuntimeError:
                # Словари мутируются reader-тредом без нашего lock'а и
                # снапшот не сошёлся — оставляем dirty, повторит фоновый поток.
                with self._save_lock:
                    self._save_dirty = True
                return
            self._write_locked_snapshot(snapshot)

    def _snapshot_locked_state(self) -> Tuple[Dict[str, Dict[str, int]], Dict[str, List[str]]]:
        """Копия текущего состояния locked/user_locked для записи в базу.

        reader-тред движка мутирует locked_by_askey напрямую (без _save_lock),
        поэтому копирование обёрнуто в ретрай на RuntimeError (dict changed
        size during iteration).
        """
        last_error: Optional[RuntimeError] = None
        for _ in range(50):
            try:
                return (
                    {askey: dict(self.locked_by_askey[askey]) for askey in ASKEY_ALL},
                    {askey: sorted(self.user_locked_by_askey[askey]) for askey in ASKEY_ALL},
                )
            except RuntimeError as e:
                last_error = e
        raise last_error if last_error is not None else RuntimeError("snapshot failed")

    def _write_locked_snapshot(self, snapshot: Tuple[Dict[str, Dict[str, int]], Dict[str, List[str]]]) -> None:
        """Пишет снапшот в settings.sqlite3 одной транзакцией (полная перезапись секции)."""
        locked_by_askey, user_locked_by_askey = snapshot
        try:
            set_orchestra_locked_state(
                {
                    askey: {hostname: int(strategy) for hostname, strategy in locked_by_askey[askey].items()}
                    for askey in ASKEY_ALL
                },
                {askey: list(user_locked_by_askey[askey]) for askey in ASKEY_ALL},
            )
            total_saved = sum(len(locked_by_askey[askey]) for askey in ASKEY_ALL)

            # Логируем детальную статистику
            stats = ", ".join(f"{askey.upper()}: {len(locked_by_askey[askey])}"
                              for askey in ASKEY_ALL if locked_by_askey[askey])
            if stats:
                log(f"Сохранено {total_saved} стратегий ({stats})", "DEBUG")

        except Exception as e:
            # Помечаем dirty обратно — фоновый поток повторит запись.
            with self._save_lock:
                self._save_dirty = True
            log(f"Ошибка сохранения стратегий в settings.sqlite3: {e}", "ERROR")

    # ==================== LOCK/UNLOCK ====================

    def lock(self, hostname: str, strategy: int, proto: str = "tls", user_lock: bool = False):
        """
        Залочивает (фиксирует) стратегию для домена.

        Args:
            hostname: Имя домена или IP
            strategy: Номер стратегии
            proto: Протокол/askey (tls/http/quic/discord/wireguard/mtproto/dns/stun/unknown)
            user_lock: True если это ручная блокировка через UI (не перезаписывается auto-lock)
        """
        hostname = hostname.lower()
        askey = self._normalize_askey(proto)

        if self._is_ignored_hostname(hostname):
            log(f"[IGNORE] Оркестратор не лочит proxy-цель: {hostname} [{askey.upper()}]", "INFO")
            if self.output_callback:
                self.output_callback(f"[INFO] Пропущен lock для proxy-цели {hostname}")
            return

        # Получаем словари settings.sqlite3 для данного askey
        target_dict = self.locked_by_askey[askey]
        user_set = self.user_locked_by_askey[askey]
        # Сохраняем стратегию
        target_dict[hostname] = strategy
        set_orchestra_locked_strategy(askey, hostname, strategy)

        # Если user_lock - добавляем в user set и сохраняем в settings.sqlite3
        if user_lock:
            user_set.add(hostname)
            set_orchestra_user_locked(askey, sorted(user_set))
            log(f"[USER] Залочена стратегия #{strategy} для {hostname} [{askey.upper()}]", "INFO")
        else:
            if hostname in user_set:
                set_orchestra_user_locked(askey, sorted(user_set))
            log(f"Залочена стратегия #{strategy} для {hostname} [{askey.upper()}]", "INFO")

        if self.output_callback:
            lock_type = "[USER] " if user_lock else ""
            self.output_callback(f"[INFO] {lock_type}Залочена стратегия #{strategy} для {hostname} [{askey.upper()}]")

        if self.lock_callback:
            self.lock_callback(hostname, strategy)

    def unlock(self, hostname: str, proto: str = "tls"):
        """
        Разлочивает (снимает фиксацию) стратегию для домена.

        Args:
            hostname: Имя домена или IP
            proto: Протокол/askey (tls/http/quic/discord/wireguard/mtproto/dns/stun/unknown)
        """
        hostname = hostname.lower()
        askey = self._normalize_askey(proto)

        # Получаем словари settings.sqlite3 для данного askey
        target_dict = self.locked_by_askey[askey]
        user_set = self.user_locked_by_askey[askey]
        if hostname in target_dict:
            old_strategy = target_dict[hostname]
            del target_dict[hostname]
            try:
                remove_orchestra_locked_target(askey, hostname)
            except Exception:
                pass

            if hostname in user_set:
                user_set.discard(hostname)
                try:
                    remove_orchestra_user_locked(askey, hostname)
                except Exception:
                    pass

            log(f"Разлочена стратегия #{old_strategy} для {hostname} [{askey.upper()}]", "INFO")

            if self.output_callback:
                self.output_callback(f"[INFO] Разлочена стратегия для {hostname} [{askey.upper()}] - начнётся переобучение")

            if self.unlock_callback:
                self.unlock_callback(hostname)

    def is_user_locked(self, hostname: str, proto: str = "tls") -> bool:
        """
        Проверяет, является ли стратегия ручной блокировкой (user lock).

        User locks не перезаписываются auto-lock от Lua.

        Args:
            hostname: Имя домена или IP
            proto: Протокол/askey (tls/http/quic/discord/wireguard/mtproto/dns/stun/unknown)

        Returns:
            True если это user lock
        """
        hostname = hostname.lower()
        askey = self._normalize_askey(proto)
        return hostname in self.user_locked_by_askey[askey]

    def clear(self) -> bool:
        """Legacy single-manager reset; the service coordinates all active writers."""
        try:
            self.flush()
            self.flush_history()
            self.reset_learning([self])
            return True
        except Exception as exc:
            log(f"Ошибка очистки данных обучения: {exc}", "ERROR")
            return False

    @staticmethod
    def reset_learning(
        managers: list["LockedStrategiesManager"],
        recalculate: Callable[[dict, dict], dict | None] | None = None,
    ) -> bool:
        """Hold every writer through commit; keep pending memory intact on rollback."""
        managers = sorted(set(managers), key=id)
        with ExitStack() as locks:
            for manager in managers:
                locks.enter_context(manager._save_write_lock)
                locks.enter_context(manager._save_lock)
            if any(m._save_dirty or m._dirty_history_targets for m in managers):
                raise RuntimeError("Не удалось сохранить состояние обучения перед сбросом")
            recalculated = reset_orchestra_learning(recalculate)
            for manager in managers:
                manager._save_dirty = False
                # Preserve references held by the runner.
                for askey in ASKEY_ALL:
                    manager.locked_by_askey[askey].clear()
                    manager.user_locked_by_askey[askey].clear()
                manager.strategy_history.clear()
                manager._dirty_history_targets.clear()

        for manager in managers:
            if manager.output_callback:
                try:
                    manager.output_callback("[INFO] Данные обучения и история сброшены")
                except Exception as exc:
                    log(f"Ошибка уведомления после сброса: {exc}", "WARNING")
        return recalculated

    def get_all(self) -> Dict[str, int]:
        """Возвращает словарь TLS locked стратегий {hostname: strategy}"""
        return self.locked_by_askey["tls"].copy()

    def get_all_by_askey(self, askey: str) -> Dict[str, int]:
        """Возвращает словарь locked стратегий для указанного askey {hostname: strategy}"""
        askey = self._normalize_askey(askey)
        return self.locked_by_askey[askey].copy()

    def get_learned_data(self) -> dict:
        """
        Возвращает данные обучения в формате для UI.

        Returns:
            Словарь с ключами для всех 9 askey:
            {
                'tls': {hostname: [strategy]},
                'http': {hostname: [strategy]},
                'quic': {ip: [strategy]},
                'discord': {ip: [strategy]},
                'wireguard': {ip: [strategy]},
                'mtproto': {hostname: [strategy]},
                'dns': {ip: [strategy]},
                'stun': {ip: [strategy]},
                'unknown': {ip: [strategy]},
                'history': {hostname: {strategy: {successes, failures, rate}}}
            }
        """
        # Загружаем если ещё не загружены
        has_any = any(self.locked_by_askey[askey] for askey in ASKEY_ALL)
        if not has_any:
            self.load()

        # Подготавливаем историю с рейтингами
        history_with_rates = {}
        for hostname, strategies in self.strategy_history.items():
            history_with_rates[hostname] = {}
            for strat_key, data in strategies.items():
                s = data.get('successes') or 0
                f = data.get('failures') or 0
                total = s + f
                rate = int((s / total) * 100) if total > 0 else 0
                history_with_rates[hostname][int(strat_key)] = {
                    'successes': s,
                    'failures': f,
                    'rate': rate
                }

        # Формируем результат для всех 9 askey
        result = {
            askey: {host: [strat] for host, strat in self.locked_by_askey[askey].items()}
            for askey in ASKEY_ALL
        }
        result['history'] = history_with_rates

        # UI всё ещё показывает короткое имя udp для общего QUIC/UDP профиля.
        result['udp'] = result['quic']

        return result

    # ==================== ИСТОРИЯ СТРАТЕГИЙ ====================

    def load_history(self):
        """Загружает историю стратегий из settings.sqlite3."""
        self.strategy_history = {}
        try:
            history_data = get_orchestra_history()
            for domain, json_str in history_data.items():
                if self._is_ignored_hostname(domain):
                    remove_orchestra_history_target(domain)
                    continue
                try:
                    if isinstance(json_str, dict):
                        self.strategy_history[domain] = json_str
                except Exception:
                    pass

            if self.strategy_history:
                log(f"Загружена история для {len(self.strategy_history)} доменов", "DEBUG")
        except Exception as e:
            log(f"Ошибка загрузки истории: {e}", "DEBUG")
            self.strategy_history = {}
        self._enforce_history_limit()

    def save_history(self):
        """Сохраняет историю стратегий в settings.sqlite3."""
        try:
            sanitized: dict[str, dict[str, dict[str, int]]] = {}
            for domain, strategies in self.strategy_history.items():
                if self._is_ignored_hostname(domain):
                    remove_orchestra_history_target(domain)
                    continue
                sanitized[domain] = strategies
            set_orchestra_history(sanitized)
            self._dirty_history_targets.clear()
            self._history_flushed_at = time.monotonic()
            log(f"Сохранена история для {len(self.strategy_history)} доменов", "DEBUG")
        except Exception as e:
            log(f"Ошибка сохранения истории: {e}", "ERROR")

    def update_history(self, hostname: str, strategy: int, successes: int, failures: int):
        """Обновляет историю для домена/стратегии (полная замена значений)"""
        if self._is_ignored_hostname(hostname):
            return
        entry = self._touch_history(hostname)
        entry[str(strategy)] = {
            'successes': successes,
            'failures': failures
        }
        self._mark_history_dirty(hostname)

    def increment_history(self, hostname: str, strategy: int, is_success: bool):
        """Инкрементирует счётчик успехов или неудач для домена/стратегии"""
        if self._is_ignored_hostname(hostname):
            return
        entry = self._touch_history(hostname)
        counters = entry.setdefault(str(strategy), {'successes': 0, 'failures': 0})
        if is_success:
            counters['successes'] += 1
        else:
            counters['failures'] += 1
        self._mark_history_dirty(hostname)

    def _touch_history(self, hostname: str) -> dict:
        """Переносит цель в конец истории: порядок ключей — от давних к свежим."""
        entry = self.strategy_history.pop(hostname, None)
        if entry is None:
            entry = {}
        self.strategy_history[hostname] = entry
        return entry

    def _enforce_history_limit(self) -> None:
        if len(self.strategy_history) <= MAX_HISTORY_TARGETS:
            return
        to_evict = len(self.strategy_history) - MAX_HISTORY_TARGETS + MAX_HISTORY_TARGETS // 10
        protected: set[str] = set()
        for askey in ASKEY_ALL:
            protected.update(self.locked_by_askey[askey])
            protected.update(self.user_locked_by_askey[askey])
        evicted = 0
        for hostname in list(self.strategy_history):
            if evicted >= to_evict:
                break
            if hostname in protected:
                continue
            del self.strategy_history[hostname]
            self._dirty_history_targets.discard(hostname)
            evicted += 1
        if evicted:
            log(f"История оркестратора: убрано {evicted} давно не встречавшихся целей", "DEBUG")
            # Полная перезапись убирает выброшенные цели и из базы.
            self.save_history()

    def _mark_history_dirty(self, hostname: str) -> None:
        self._dirty_history_targets.add(hostname)
        self._enforce_history_limit()
        if time.monotonic() - self._history_flushed_at >= HISTORY_FLUSH_INTERVAL_SECONDS:
            self.flush_history()

    def flush_history(self) -> None:
        """Пишет в базу историю только изменившихся целей одной транзакцией."""
        dirty = self._dirty_history_targets
        self._dirty_history_targets = set()
        self._history_flushed_at = time.monotonic()
        items = {
            hostname: self.strategy_history[hostname]
            for hostname in dirty
            if hostname in self.strategy_history
        }
        if not items:
            return
        try:
            set_orchestra_history_for_targets(items)
        except Exception as e:
            self._dirty_history_targets |= dirty
            log(f"Ошибка сохранения истории: {e}", "ERROR")

    def get_history_for_domain(self, hostname: str) -> dict:
        """Возвращает историю стратегий для домена с рейтингами"""
        if hostname not in self.strategy_history:
            return {}

        result = {}
        for strat_key, data in self.strategy_history[hostname].items():
            s = data.get('successes') or 0
            f = data.get('failures') or 0
            total = s + f
            rate = int((s / total) * 100) if total > 0 else 0
            result[int(strat_key)] = {
                'successes': s,
                'failures': f,
                'rate': rate
            }
        return result

    def get_best_strategy_from_history(self, hostname: str, exclude_strategy: int = None) -> Optional[int]:
        """
        Находит лучшую стратегию из истории для домена.

        Args:
            hostname: Домен для поиска
            exclude_strategy: Стратегия для исключения

        Returns:
            Номер лучшей стратегии или None
        """
        if hostname not in self.strategy_history:
            return None

        best_strategy = None
        best_rate = -1

        for strat_key, data in self.strategy_history[hostname].items():
            strat_num = int(strat_key)

            # Пропускаем исключённую стратегию
            if exclude_strategy is not None and strat_num == exclude_strategy:
                continue

            # Пропускаем заблокированные
            if self.blocked_manager and self.blocked_manager.is_blocked(hostname, strat_num):
                continue

            successes = data.get('successes') or 0
            failures = data.get('failures') or 0
            total = successes + failures

            if total == 0:
                continue

            rate = (successes / total) * 100

            if rate > best_rate:
                best_rate = rate
                best_strategy = strat_num

        return best_strategy
