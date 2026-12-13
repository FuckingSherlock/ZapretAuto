# Copy-out из zapretgui/src/orchestra/commands.py (адаптация только импортов).
#
# ``set_setting`` в доноре шёл в settings/dpi/public.set_orchestra_setting —
# слой настроек поверх ядра. Здесь его роль исполняет service-слой
# (OrchestraService.settings_update, маппинг ключей как в донорском
# settings/dpi/commands.py::set_orchestra_setting), поэтому импорт
# отложенный: service появляется позже и может отсутствовать при
# автономном использовании ядра (engine-цикл), тогда no-op + лог.
from __future__ import annotations

from orch.core.blocked_strategies_manager import ASKEY_ALL


def create_loaded_locked_manager():
    from orch.core.locked_strategies_manager import LockedStrategiesManager

    manager = LockedStrategiesManager()
    manager.load()
    return manager


def create_loaded_blocked_manager():
    from orch.core.blocked_strategies_manager import BlockedStrategiesManager

    manager = BlockedStrategiesManager()
    manager.load()
    return manager


def is_default_blocked_pass_domain(hostname: str) -> bool:
    from orch.core.blocked_strategies_manager import is_default_blocked_pass_domain as _is_default

    return bool(_is_default(hostname))


def get_whitelist_snapshot(orchestra_runner=None, *, whitelist_service, refresh: bool = False):
    return whitelist_service.get_snapshot(
        orchestra_runner,
        refresh=refresh,
    )


def add_whitelist_domain(orchestra_runner, domain: str, *, whitelist_service) -> bool:
    return bool(whitelist_service.add_domain(orchestra_runner, domain))


def remove_whitelist_domain(orchestra_runner, domain: str, *, whitelist_service) -> bool:
    return bool(whitelist_service.remove_domain(orchestra_runner, domain))


def clear_whitelist_user_domains(orchestra_runner, domains: list[str], *, whitelist_service) -> int:
    return int(whitelist_service.clear_user_domains(orchestra_runner, domains))


def set_setting(key: str, value, *, runner=None) -> None:
    # Отложенная точка инъекции сервиса настроек (см. докстринг модуля).
    try:
        from orch.service.commands import get_service
    except ImportError as exc:
        from orch.infra.logger import log

        log(f"set_setting: service-слой недоступен ({exc}), настройка {key!r} не применена", "WARNING")
        return
    from orch.infra.logger import log

    try:
        get_service().settings_update({key: value})
    except Exception as exc:
        log(f"set_setting({key!r}) не удался: {exc}", "WARNING")
