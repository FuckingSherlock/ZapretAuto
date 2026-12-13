"""Инфраструктурные адаптеры оркестратора (замена провайдеров zapretgui).

Модули:
- ``config``           — загрузка config.toml + пути приложения;
- ``logger``           — мини-логгер (замена log.log);
- ``layout``           — путевой провайдер (замена config/runtime_layout для.runner);
- ``storage``           — собственное SQLite-хранилище (замена settings/store);
- ``engine_workspace`` — зеркало движка в data/engine (синка read-only установки).
"""
