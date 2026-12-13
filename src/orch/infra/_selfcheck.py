"""Самопроверка storage (Chunk A, приёмка): запись+чтение каждого класса ключей.

Запускается БЕЗ touching реальной data/orch.sqlite — база перецепляется
на временный файл (см. storage.set_database_path):

    PYTHONUTF8=1 .venv/Scripts/python.exe -m orch.infra._selfcheck

Проверяет: дефолты, settings.*, whitelist, locked/user_locked/user_blocked,
history (все 41 функция по классам), нормализацию ключей/askey,
персистентность и import_from_zapretgui (чистый импорт + merge
с приоритетом наших данных).
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
from pathlib import Path

from orch.infra import storage


def _check(condition: object, message: str) -> None:
    if not condition:
        raise AssertionError(f"selfcheck: {message}")


def _make_fake_zapretgui_db(path: Path, orchestra: dict) -> None:
    """Создаёт settings.sqlite3 с донорской схемой (таблица settings_sections)."""
    payload = json.dumps(orchestra, ensure_ascii=False, sort_keys=True)
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE settings_sections (
                section TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                updated_at_ms INTEGER NOT NULL
            );
            """
        )
        connection.execute(
            "INSERT INTO settings_sections(section, payload, updated_at_ms) VALUES(?, ?, ?)",
            ("orchestra", payload, 0),
        )
        connection.commit()
    finally:
        connection.close()


def _check_defaults() -> None:
    _check(storage.get_orchestra_strict_detection() is True, "дефолт strict_detection")
    _check(storage.get_orchestra_keep_debug_file() is False, "дефолт keep_debug_file")
    _check(storage.get_orchestra_auto_restart_on_discord_fail() is True, "дефолт auto_restart_on_discord_fail")
    _check(storage.get_orchestra_discord_fails_for_restart() == 3, "дефолт discord_fails_for_restart")
    _check(storage.get_orchestra_lock_successes() == 3, "дефолт lock_successes")
    _check(storage.get_orchestra_unlock_fails() == 3, "дефолт unlock_fails")
    _check(storage.get_orchestra_whitelist_user_domains() == [], "дефолт whitelist")
    _check(storage.get_orchestra_history() == {}, "дефолт history")
    for askey in storage.ORCHESTRA_ASKEYS:
        _check(storage.get_orchestra_locked_map(askey) == {}, f"дефолт locked.{askey}")
        _check(storage.get_orchestra_user_locked(askey) == [], f"дефолт user_locked.{askey}")
        _check(storage.get_orchestra_user_blocked(askey) == {}, f"дефолт user_blocked.{askey}")
    # Нормализация askey: неизвестное значение читается как tls (как в доноре).
    _check(storage.get_orchestra_locked_map("bogus") == {}, "нормализация askey -> tls")


def _check_settings() -> None:
    _check(storage.set_orchestra_strict_detection(False) is True, "set strict_detection вернул True")
    _check(storage.get_orchestra_strict_detection() is False, "strict_detection после set")
    _check(storage.set_orchestra_keep_debug_file(True) is True, "set keep_debug_file")
    _check(storage.get_orchestra_keep_debug_file() is True, "keep_debug_file после set")
    _check(storage.set_orchestra_auto_restart_on_discord_fail(False) is True, "set auto_restart")
    _check(storage.get_orchestra_auto_restart_on_discord_fail() is False, "auto_restart после set")
    _check(storage.set_orchestra_discord_fails_for_restart(7) is True, "set discord_fails")
    _check(storage.get_orchestra_discord_fails_for_restart() == 7, "discord_fails после set")
    _check(storage.set_orchestra_lock_successes(5) is True, "set lock_successes")
    _check(storage.get_orchestra_lock_successes() == 5, "lock_successes после set")
    _check(storage.set_orchestra_unlock_fails(9) is True, "set unlock_fails")
    _check(storage.get_orchestra_unlock_fails() == 9, "unlock_fails после set")
    updated = storage.set_orchestra_settings({"lock_successes": 11})
    _check(updated["lock_successes"] == 11, "set_orchestra_settings вернул раздел")
    _check(storage.get_orchestra_lock_successes() == 11, "lock_successes через set_orchestra_settings")


def _check_whitelist() -> None:
    _check(storage.add_orchestra_whitelist_domain("Example.COM") is True, "add whitelist domain")
    _check(storage.add_orchestra_whitelist_domain("example.com") is True, "add дубль whitelist")
    _check(storage.add_orchestra_whitelist_domain("second.org") is True, "add second whitelist")
    domains = storage.get_orchestra_whitelist_user_domains()
    _check(domains == ["example.com", "second.org"], f"whitelist после добавлений: {domains}")
    _check(storage.remove_orchestra_whitelist_domain("SECOND.ORG") is True, "remove whitelist")
    _check(storage.get_orchestra_whitelist_user_domains() == ["example.com"], "whitelist после удаления")
    _check(storage.clear_orchestra_whitelist_user_domains() is True, "clear whitelist")
    _check(storage.get_orchestra_whitelist_user_domains() == [], "whitelist после очистки")


def _check_locked() -> None:
    _check(storage.set_orchestra_locked_map("tls", {"YouTube.com": 2}) is True, "set locked map")
    locked = storage.get_orchestra_locked_map("tls")
    _check(locked == {"youtube.com": 2}, f"locked map после set: {locked}")
    _check(storage.set_orchestra_locked_strategy("quic", "HostA.ru", 5) is True, "set locked strategy")
    _check(storage.set_orchestra_locked_strategy("quic", "", 5) is False, "locked strategy с пустым target -> False")
    _check(storage.get_orchestra_locked_map("quic") == {"hosta.ru": 5}, "locked strategy сохранён")
    ok = storage.set_orchestra_locked_state(
        {"tls": {"one.com": 1}, "STUN": {"two.com": 2}},
        {"tls": ["One.com", " two.com "], "STUN": ["node.io"]},
    )
    _check(ok is True, "set_orchestra_locked_state")
    _check(storage.get_orchestra_locked_map("tls") == {"one.com": 1}, "locked_state: tls")
    _check(storage.get_orchestra_locked_map("stun") == {"two.com": 2}, "locked_state: stun (регистр askey)")
    # Askey вне транзакции не тронуты (донор пишет только переданные askey).
    _check(storage.get_orchestra_locked_map("quic") == {"hosta.ru": 5}, "locked_state: quic не тронут")
    _check(storage.get_orchestra_locked_map("BOGUS") == {"one.com": 1}, "locked_state: BOGUS -> tls")
    _check(
        storage.get_orchestra_user_locked("tls") == ["one.com", "two.com"],
        f"locked_state: user_locked tls: {storage.get_orchestra_user_locked('tls')}",
    )
    _check(storage.get_orchestra_user_locked("stun") == ["node.io"], "locked_state: user_locked stun")
    _check(storage.remove_orchestra_locked_target("tls", "ONE.com") is True, "remove locked target")
    _check(storage.get_orchestra_locked_map("tls") == {}, "locked после remove")
    _check(storage.clear_orchestra_locked_map("stun") is True, "clear locked map")


def _check_user_locked() -> None:
    _check(storage.add_orchestra_user_locked("discord", "Voice.Example.com") is True, "add user_locked")
    _check(storage.add_orchestra_user_locked("discord", "voice.example.com") is True, "add дубль user_locked")
    _check(storage.get_orchestra_user_locked("discord") == ["voice.example.com"], "user_locked после add")
    _check(storage.remove_orchestra_user_locked("discord", "VOICE.example.com") is True, "remove user_locked")
    _check(storage.get_orchestra_user_locked("discord") == [], "user_locked после remove")
    _check(storage.set_orchestra_user_locked("dns", ["A.io", "B.io", "a.io"]) is True, "set user_locked")
    _check(storage.get_orchestra_user_locked("dns") == ["a.io", "b.io"], "user_locked нормализован и уникален")
    _check(storage.clear_orchestra_user_locked("dns") is True, "clear user_locked")
    _check(storage.get_orchestra_user_locked("dns") == [], "user_locked после clear")


def _check_user_blocked() -> None:
    _check(storage.set_orchestra_user_blocked("http", {"Site.ru": [1, 2, 2, "3"]}) is True, "set user_blocked")
    blocked = storage.get_orchestra_user_blocked("http")
    _check(blocked == {"site.ru": [1, 2, 3]}, f"user_blocked после set: {blocked}")
    _check(storage.set_orchestra_user_blocked_strategies("http", "site.ru", [4, 4, 5]) is True, "set blocked strategies")
    _check(storage.get_orchestra_user_blocked("http") == {"site.ru": [4, 5]}, "blocked strategies заменены")
    _check(storage.set_orchestra_user_blocked_strategies("http", "site.ru", []) is True, "пустой список strategies")
    # Пустой список удаляет цель (семантика донора).
    _check(storage.get_orchestra_user_blocked("http") == {}, "blocked пустой список удалил цель")
    _check(storage.set_orchestra_user_blocked_strategies("mtproto", "", [1]) is False, "blocked пустой target -> False")
    _check(storage.set_orchestra_user_blocked("wireguard", {"w.io": [9]}) is True, "set user_blocked wg")
    _check(storage.remove_orchestra_user_blocked_target("wireguard", "W.IO") is True, "remove blocked target")
    _check(storage.get_orchestra_user_blocked("wireguard") == {}, "blocked после remove")
    _check(storage.clear_orchestra_user_blocked("unknown") is True, "clear blocked")


def _check_history() -> None:
    history = {"target.example": {"s1": {"successes": 3, "failures": 1}, "s2": {"successes": 1, "failures": 0}}}
    _check(storage.set_orchestra_history(history) is True, "set history")
    _check(storage.get_orchestra_history() == history, "history после set")
    _check(
        storage.get_orchestra_history_for_target("TARGET.Example") == history["target.example"],
        "history_for_target нормализует цель",
    )
    _check(storage.get_orchestra_history_for_target("missing.io") == {}, "history_for_target без данных")
    count = storage.set_orchestra_history_for_targets(
        {
            "other.io": {"s1": {"successes": 2, "failures": 0}},
            "": {"s1": {"successes": 1, "failures": 0}},  # пустая цель игнорируется
        }
    )
    _check(count == 1, f"set_for_targets вернул 1, получено {count}")
    _check("other.io" in storage.get_orchestra_history(), "set_for_targets дописал цель")
    _check(storage.remove_orchestra_history_target("other.io") is True, "remove history target")
    _check("other.io" not in storage.get_orchestra_history(), "history после remove")
    _check(storage.clear_orchestra_history() is True, "clear history")
    _check(storage.get_orchestra_history() == {}, "history после clear")


def _check_import_a_missing(tmp_path: Path) -> None:
    counters = storage.import_from_zapretgui(tmp_path / "missing.sqlite3")
    _check(counters["found"] == 0, "import: несуществующий источник -> found=0")
    _check(counters["imported"] == 0, "import: несуществующий источник -> imported=0")


def _check_import_b_fresh(tmp_path: Path) -> Path:
    """Чистый импорт в пустую базу. Возвращает путь к базе-донору."""
    source_db = tmp_path / "settings.sqlite3"
    _make_fake_zapretgui_db(
        source_db,
        {
            "settings": {"strict_detection": False, "discord_fails_for_restart": 5},
            "whitelist": {"user_domains": ["Imported.ORG", "imported.org"]},
            "locked": {"tls": {"donor.com": 1}},
            "user_locked": {"quic": ["donor-voice.example"]},
            "user_blocked": {"http": {"bad.io": [7, 7]}},
            "history": {"site.example": {"s1": {"successes": 4, "failures": 2}}},
        },
    )
    counters = storage.import_from_zapretgui(source_db)
    _check(counters["found"] == 1, "import: found=1")
    _check(counters["imported"] == 1, "import: imported=1")
    _check(counters["merged"] == 0, "import: чистый импорт, merged=0")
    _check(counters["locked"] == 1, f"import: locked=1, получено {counters['locked']}")
    _check(
        counters["whitelist"] == 1,
        f"import: whitelist=1 (нормализация дублей), получено {counters['whitelist']}",
    )
    _check(storage.get_orchestra_strict_detection() is False, "import: strict_detection из донора")
    _check(storage.get_orchestra_discord_fails_for_restart() == 5, "import: discord_fails из донора")
    _check(storage.get_orchestra_locked_map("tls") == {"donor.com": 1}, "import: locked из донора")
    _check(storage.get_orchestra_whitelist_user_domains() == ["imported.org"], "import: whitelist из донора")
    _check(storage.get_orchestra_user_blocked("http") == {"bad.io": [7]}, "import: user_blocked из донора")
    _check(storage.get_orchestra_user_locked("quic") == ["donor-voice.example"], "import: user_locked из донора")
    _check("site.example" in storage.get_orchestra_history(), "import: history из донора")
    return source_db


def _check_import_c_merge_priority(source_db: Path) -> None:
    """Merge: наши данные приоритетнее донорских; повторный merge ничего не пишет."""
    _check(storage.set_orchestra_locked_strategy("tls", "donor.com", 9) is True, "наша locked перезапись")
    counters = storage.import_from_zapretgui(source_db)
    _check(counters["found"] == 1 and counters["merged"] == 1, "import: повторный -> merge")
    # Наше значение перекрыло донорское, новых записей донор не принёс — записи нет.
    _check(counters["imported"] == 0, "merge: донор не добавил ничего нового (imported=0)")
    _check(storage.get_orchestra_locked_map("tls") == {"donor.com": 9}, "merge: наши данные приоритетнее")
    counters = storage.import_from_zapretgui(source_db)
    _check(counters["imported"] == 0, "merge без изменений: повторный imported=0")


def _check_import_d_merge_new(tmp_path: Path) -> None:
    """Merge добавляет новые записи донора, не затирая наши."""
    source_db = tmp_path / "settings2.sqlite3"
    _make_fake_zapretgui_db(
        source_db,
        {"locked": {"tls": {"new-donor.com": 3}}},
    )
    before = storage.get_orchestra_strict_detection()
    counters = storage.import_from_zapretgui(source_db)
    _check(counters["locked"] == 1, f"merge: добавлена 1 новая lock (получено {counters['locked']})")
    _check(counters["settings"] == 0, f"merge: settings не менялись (получено {counters['settings']})")
    _check(
        storage.get_orchestra_locked_map("tls") == {"donor.com": 9, "new-donor.com": 3},
        "merge: и наша, и новая записи",
    )
    _check(storage.get_orchestra_strict_detection() is before, "merge: наши settings не тронуты")


def run_selfcheck() -> bool:
    with tempfile.TemporaryDirectory(prefix="orch-selfcheck-") as tmp:
        tmp_path = Path(tmp)
        storage.set_database_path(tmp_path / "orch.sqlite")
        try:
            _check_defaults()
            _check_settings()
            _check_whitelist()
            _check_locked()
            _check_user_locked()
            _check_user_blocked()
            _check_history()

            # Импорт-тесты — на отдельной СВЕЖЕЙ базе (наша каноническая к этому
            # моменту уже несёт данные, что означает merge-ветку).
            storage.set_database_path(tmp_path / "orch-import.sqlite")
            _check_defaults()
            _check_import_a_missing(tmp_path)
            source_db = _check_import_b_fresh(tmp_path)
            _check_import_c_merge_priority(source_db)
            _check_import_d_merge_new(tmp_path)

            # Персистентность: переоткрываем базу (кэш/соединение сброшены) и перечитываем.
            storage.close_database()
            _check(
                storage.get_orchestra_locked_map("tls") == {"donor.com": 9, "new-donor.com": 3},
                "персистентность: locked после переоткрытия базы",
            )
            _check("site.example" in storage.get_orchestra_history(), "персистентность: history")
        finally:
            storage.close_database()
            storage.set_database_path(None)
    return True


def main() -> int:
    ok = run_selfcheck()
    print("SELF-CHECK STORAGE: OK" if ok else "SELF-CHECK STORAGE: FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    if __package__ in (None, ""):
        # Прямой запуск файлом: кладём src/ в sys.path и входим как пакет.
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from orch.infra._selfcheck import main as _package_main

        raise SystemExit(_package_main())
    raise SystemExit(main())
