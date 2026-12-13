"""Регрессия main-агента: src/orch/app.py снова парсится (два SyntaxError чинены)
и импортируется без запуска uvicorn.

- ast.parse проходит для всех src/**/*.py (включая app.py);
- import orch.app ничего не слушает: uvicorn.Server не создан, новых
  LISTEN-сокетов нет; main() при импорте не вызывается (запуск — только под
  ``if __name__ == "__main__"``), main() НЕ вызываем.
"""

from __future__ import annotations

import ast
import importlib
import os
import sys

import psutil
import pytest

from conftest import SRC_DIR


def _all_src_py_files():
    return sorted(SRC_DIR.rglob("*.py"))


class TestSrcParses:
    def test_all_src_files_ast_parse(self):
        files = _all_src_py_files()
        assert files, "src/ пустой?"
        errors: list[str] = []
        for path in files:
            try:
                ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            except SyntaxError as exc:
                errors.append(f"{path}: {exc}")
        assert not errors, "SyntaxError в src:\n" + "\n".join(errors)

    def test_app_py_specifically_parses_and_defines_main(self):
        path = SRC_DIR / "orch" / "app.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        functions = {
            node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert {"main", "acquire_single_instance", "load_config", "is_admin"} <= functions
        # main() запускается только под __main__-guard
        guards = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and "__main__" in ast.unparse(node.test)
        ]
        assert guards, "ожидался if __name__ == '__main__' guard"

    def test_app_py_known_syntax_fixes_present(self):
        # регрессия на два починенных SyntaxError: kernel32.GetLastError() — вызов
        # (упоминание в докстринге acquire_single_instance), а app = create_app(...)
        # и uvicorn.Server(...) — отдельные statements
        src = (SRC_DIR / "orch" / "app.py").read_text(encoding="utf-8")
        assert "kernel32.GetLastError()" in src
        assert "kernel32 GetLastError" not in src
        assert "app = create_app(" in src
        assert "create_app()    " not in src


def _own_listen_tcp_sockets() -> set:
    me = os.getpid()
    out: set = set()
    for conn in psutil.net_connections(kind="tcp"):
        if conn.pid == me and conn.status == psutil.CONN_LISTEN and conn.laddr:
            out.add((conn.laddr.ip, conn.laddr.port))
    return out


class TestImportOrchApp:
    def test_import_does_not_start_uvicorn(self, monkeypatch):
        import uvicorn

        created: list = []

        class _GuardServer:
            def __init__(self, *args, **kwargs):
                created.append((args, kwargs))

            def run(self):  # pragma: no cover - не должен вызываться
                raise AssertionError("uvicorn.Server.run вызван при импорте orch.app")

        monkeypatch.setattr(uvicorn, "Server", _GuardServer)

        before = _own_listen_tcp_sockets()
        sys.modules.pop("orch.app", None)
        module = importlib.import_module("orch.app")
        after = _own_listen_tcp_sockets()

        assert created == [], "uvicorn.Server создан при импорте — main() стартанул?"
        assert after == before, f"при импорте появились LISTEN-сокеты: {after - before}"
        assert callable(module.main)
        # CONFIG_PATH выпилен: app.py читает конфиг через orch.infra.config
        # (project_root-aware; старый путь src/config.toml промахивался в dev
        # и в frozen — приложение молча жило на дефолтах).
        assert not hasattr(module, "CONFIG_PATH")
