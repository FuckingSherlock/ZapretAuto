"""Синтетический тест-сьют оркестратора (без запуска движка на живом ПК).

Изоляция окружения на каждый тест:

- ``layout.activate(zapret_root=<tmp fake install>, data_root=<tmp>)`` —
  синглтон ApplicationPaths всегда указывает во временную установку;
- ``storage.set_database_path(<tmp>/orch.sqlite)`` — база всегда временная,
  ``data/orch.sqlite`` проекта не трогается;
- ``ORCH_PROJECT_ROOT`` перенаправляется в сессионный временный каталог ДО
  любого импорта ``orch.*``, поэтому даже fallback-пути (например,
  ``orch-app.log`` мини-логгера) не попадают в ``data/`` проекта.

Никаких реальных winws/WinDivert/админ-элеваций: runner везде заменён
стабом (``StubRunner``), движок не запускается ни разу.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

# ДО импорта orch.*: весь fallback-«data/» проекта уводится во временный каталог.
SESSION_TMP = Path(tempfile.mkdtemp(prefix="orch-tests-session-"))
os.environ["ORCH_PROJECT_ROOT"] = str(SESSION_TMP)

# Туда же — сессионный config.toml с выключенными фоновыми фичами: module-level
# ``app = create_app()`` в orch.service.api при импорте зовёт svc.start(), а та при
# дефолтном process_rules_enabled=true стартует daemon-резолвер, который пишет
# data/lists/exclude-endpoints.ipset в data_root АКТИВНОГО на тот момент теста.
# В тестах резолвер не нужен — каждый тест включает его явно, где проверяет.
# [dns] — по той же причине (create_app стартует DnsPolicy; сессия без сети).
(SESSION_TMP / "config.toml").write_text(
    "[process_rules]\nenabled = false\n\n[dns]\nenabled = false\n",
    encoding="utf-8",
)

# Импорты orch — строго после подмены окружения.
from orch.infra import layout as layout_module  # noqa: E402
from orch.infra import storage as storage_module  # noqa: E402

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def make_fake_install(root: Path) -> Path:
    """Синтетическая read-only «установка Zapret» в tmp (только файлы).

    exe/ — плоская; lua/ и bin/ и windivert.filter/ — с вложенностью, чтобы
    проверить рекурсию зеркала. Каталог user/ — для фейковой settings.sqlite3
    донора (записывается тестами при необходимости).
    """
    install = root / "install"
    (install / "exe").mkdir(parents=True)
    (install / "exe" / "winws2.exe").write_bytes(b"MZ-stub")
    (install / "exe" / "WinDivert.dll").write_bytes(b"DLL-stub")
    (install / "exe" / "Readme.txt").write_bytes(b"readme-stub")

    (install / "lua").mkdir()
    (install / "lua" / "circular-config.txt").write_text(
        "# WinDivert filters\n--wf-tcp-out=80,443\n", encoding="utf-8"
    )
    (install / "lua" / "zapret-lib.lua").write_text("-- stub lib\n", encoding="utf-8")
    (install / "lua" / "subdir").mkdir()
    (install / "lua" / "subdir" / "deep.lua").write_text("-- stub deep\n", encoding="utf-8")

    (install / "bin").mkdir()
    (install / "bin" / "tls_clienthello_1.bin").write_bytes(b"\x16\x03stub")
    (install / "bin" / "quic_nested").mkdir()
    (install / "bin" / "quic_nested" / "quic_1.bin").write_bytes(b"\xc3stub")

    (install / "windivert.filter").mkdir()
    (install / "windivert.filter" / "part_tcp.txt").write_text("(tcp)\n", encoding="utf-8")

    # lists/ не входит в MIRROR_ITEMS, но есть в Layout (install_lists_dir).
    (install / "lists" / "base").mkdir(parents=True)
    (install / "lists" / "base" / "base-udp-subnets.txt").write_text("8.8.8.8/32\n", encoding="utf-8")
    return install


def make_fake_zapretgui_db(install: Path, orchestra: dict) -> Path:
    """Фейковая settings.sqlite3 донора (схема settings.merge: settings_sections)."""
    assert orchestra is not None
    db_path = install / "user" / "settings.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "CREATE TABLE settings_sections (section TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at_ms INTEGER)"
        )
        connection.execute(
            "INSERT INTO settings_sections(section, payload, updated_at_ms) VALUES(?, ?, ?)",
            ("orchestra", json.dumps(orchestra), 1),
        )
        connection.commit()
    finally:
        connection.close()
    return db_path


ASKEY_ALL = ("tls", "http", "quic", "discord", "wireguard", "mtproto", "dns", "stun", "unknown")


class FakeLockedManager:
    """Стаб LockedStrategiesManager: только API, используемый workflow-ами."""

    def __init__(self, locked_by_askey: dict | None = None, strategy_history: dict | None = None):
        self.locked_by_askey = {askey: {} for askey in ASKEY_ALL}
        for askey, mapping in (locked_by_askey or {}).items():
            self.locked_by_askey[askey] = dict(mapping)
        # отдельный учёт user-локов (в реальном менеджере — storage user_locked)
        self._user_locked: set = set()
        self.strategy_history = dict(strategy_history or {})
        self._dirty_history_targets: set = set()
        self.calls: list = []

    def load(self) -> dict:
        self.calls.append("load")
        return dict(self.locked_by_askey)

    def lock(self, hostname: str, strategy: int, askey: str = "tls", user_lock: bool = False) -> None:
        self.calls.append(("lock", hostname, strategy, askey, user_lock))
        self.locked_by_askey.setdefault(askey, {})[hostname] = strategy
        if user_lock:
            self._user_locked.add((hostname, askey))

    def unlock(self, hostname: str, askey: str = "tls") -> bool:
        self.calls.append(("unlock", hostname, askey))
        self._user_locked.discard((hostname, askey))
        return self.locked_by_askey.get(askey, {}).pop(hostname, None) is not None

    def is_user_locked(self, hostname: str, askey: str = "tls") -> bool:
        return (hostname, askey) in self._user_locked


class FakeBlockedManager:
    """Стаб BlockedStrategiesManager: только API, используемый workflow-ами."""

    def __init__(self, blocked_by_askey: dict | None = None, default_blocked: set | None = None):
        from orch.core.blocked_strategies_manager import ASKEY_ALL as _ASKEY_ALL

        self.blocked_by_askey = {askey: {} for askey in _ASKEY_ALL}
        for askey, mapping in (blocked_by_askey or {}).items():
            self.blocked_by_askey[askey] = dict(mapping)
        self.default_blocked = set(default_blocked or ())
        self.calls: list = []

    def load(self) -> None:
        self.calls.append("load")

    def block(self, hostname: str, strategy: int, askey: str = "tls", user_block: bool = False) -> None:
        self.calls.append(("block", hostname, strategy, askey, user_block))

    def unblock(self, hostname: str, strategy: int, askey: str = "tls") -> bool:
        self.calls.append(("unblock", hostname, strategy, askey))
        return True

    def clear(self) -> None:
        self.calls.append("clear")

    def is_blocked(self, hostname: str, strategy: int, askey: str = "tls") -> bool:
        return strategy in self.blocked_by_askey.get(askey, {}).get(hostname, ())

    def is_default_blocked(self, hostname: str, strategy: int) -> bool:
        return (hostname, strategy) in self.default_blocked


class StubRunner:
    """Процессный стаб OrchestraRunner: ни одного реального процесса.

    Методы — ровно те, что зовут OrchestraService и workflow-ы
    (orch/service/commands.py, orch/domain/*).
    """

    def __init__(
        self,
        locked_manager: FakeLockedManager | None = None,
        blocked_manager: FakeBlockedManager | None = None,
        learned: dict | None = None,
        log_history: list[dict] | None = None,
        whitelist: list[dict] | None = None,
    ) -> None:
        self.locked_manager = locked_manager or FakeLockedManager()
        self.blocked_manager = blocked_manager or FakeBlockedManager()
        self.running = False
        self.current_log_id = "20261124_120000"
        self.last_start_error = ""
        self.last_exit_info = None
        self.restart_calls = 0
        self.start_calls = 0
        self.stop_calls = 0
        self.cleared_learned = 0
        self.learned = learned if learned is not None else {}
        self._log_history = log_history or [
            {"id": "20261124_120000", "size": 1024, "created": "2026-11-24 12:00"},
            {"id": "20261123_222119", "size": 2048, "created": "2026-11-23 22:21"},
        ]
        self.logs = {"20261124_120000": "stub log line 1\n", "20261123_222119": "stub log line 2\n"}
        self.whitelist_entries = whitelist if whitelist is not None else [
            {"domain": "default.example", "is_default": True},
            {"domain": "user.example", "is_default": False},
        ]
        self.whitelist_adds: list[str] = []
        self.whitelist_removes: list[str] = []

    def is_running(self) -> bool:
        return self.running

    def get_pid(self):
        return 4242 if self.running else None

    def start(self) -> bool:
        self.start_calls += 1
        self.running = True
        return True

    def stop(self) -> bool:
        self.stop_calls += 1
        self.running = False
        return True

    def restart(self) -> bool:
        self.restart_calls += 1
        return True

    def _generate_learned_lua(self) -> None:  # его зовёт workflow после user-lock
        self.generate_learned_calls = getattr(self, "generate_learned_calls", 0) + 1

    def clear_learned_data(self) -> bool:
        self.cleared_learned += 1
        return True

    def get_learned_data(self) -> dict:
        return self.learned

    def get_log_history(self) -> list[dict]:
        return list(self._log_history)

    def get_log_content(self, log_id: str, max_bytes: int = 1_048_576):
        return self.logs.get(log_id)

    def delete_log(self, log_id: str) -> bool:
        if log_id in self.logs:
            self.logs.pop(log_id)
            return True
        return False

    def clear_all_logs(self) -> int:
        deleted = len(self.logs)
        self.logs.clear()
        return deleted

    def get_whitelist(self) -> list[dict]:
        return list(self.whitelist_entries)

    def add_to_whitelist(self, domain: str) -> bool:
        self.whitelist_adds.append(domain)
        return True

    def remove_from_whitelist(self, domain: str) -> bool:
        self.whitelist_removes.append(domain)
        return True


@pytest.fixture(autouse=True)
def env(tmp_path):
    """Активация Layout на tmp-установку + временная база стора.

    Авто-use: каждый тест видит отдельные synthetic-установку и data/,
    data/ проекта не затрагивается вообще.
    """
    install = make_fake_install(tmp_path)
    data_root = tmp_path / "data"
    layout_module.activate(zapret_root=install, data_root=data_root)
    db_path = data_root / "orch.sqlite"
    storage_module.set_database_path(db_path)
    storage_module.close_database()
    env_ns = SimpleNamespace(
        install=install,
        data_root=data_root,
        db_path=db_path,
        tmp=tmp_path,
        layout=layout_module.get_layout(),
    )
    yield env_ns
    # Закрываем все живые LockedStrategiesManager ДО выбрасывания tmp-базы:
    # close() = flush pending в ещё ТЕКУЩУЮ (нашу) базу + остановка фонового
    # потока записи. Без этого discarded-менеджер с dirty-флагом через ≤2 c
    # писал бы устаревший снапшот в базу СЛЕДУЮЩЕГО теста (чужие локи).
    from orch.core.locked_strategies_manager import close_all_managers

    close_all_managers()
    storage_module.close_database()
    storage_module.set_database_path(None)


@pytest.fixture(autouse=True)
def _stop_process_resolver_threads(monkeypatch):
    """Любой ProcessRulesResolver, запущенный тестом (в т.ч. косвенно через
    service.start() в create_app), останавливается после теста.

    Иначе его поток-цикд продолжает run_once и пишет exclude-endpoints.ipset
    в get_lists_dir() ТЕКУЩЕГО env — то есть в tmp-каталог уже следующего теста
    (флейки вида «файл появился сам»). Поведение продукта не меняется.
    """
    from orch.core import process_rules as _pr

    started: list = []
    original_start = _pr.ProcessRulesResolver.start

    def _tracking_start(self):
        started.append(self)
        return original_start(self)

    monkeypatch.setattr(_pr.ProcessRulesResolver, "start", _tracking_start)
    yield
    for resolver in started:
        try:
            resolver.stop()
        except Exception:
            pass


@pytest.fixture()
def fake_install_maker(tmp_path):
    return make_fake_install


@pytest.fixture()
def zapretgui_db_maker():
    return make_fake_zapretgui_db


@pytest.fixture()
def log_sample_lines() -> list[str]:
    path = FIXTURES_DIR / "log_sample.txt"
    if not path.is_file():
        pytest.skip("fixtures/log_sample.txt не сгенерирован (tests/tools/extract_log_sample.py)")
    return [line.rstrip("\r\n") for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
