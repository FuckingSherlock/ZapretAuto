"""Регрессия windowed-startup: PyInstaller onefile с console=False.

В windowed-exe sys.stdout/sys.stderr == None, и тогда
uvicorn.Config(...).configure_logging() падает:
uvicorn/logging.py DefaultFormatter.__init__ -> sys.stdout.isatty() ->
AttributeError -> ValueError: Unable to configure formatter 'default'.

Фикс в src/orch/app.py: ensure_console_streams() (None -> io.StringIO() для
sys.stdout/sys.stderr) и её вызов в начале main() — ПОСЛЕ захвата флага
windowed (признак windowed-exe читается из sys.stderr is None ДО подмены
стримов, иначе теряется). Покрытие по спеке:

1) ensure_console_streams(): None-стримы подменяются (isatty() -> False),
   повторный вызов идемпотентен, существующие стримы не подменяются (по id);
2) сам баг: configure_logging() при sys.stdout=None падает с ValueError
   (контроль, что тест реально ловит баг), после ensure_console_streams() — нет;
3) AST src/orch/app.py: ensure_console_streams() определена на уровне модуля,
   в main() сначала windowed = sys.stderr is None, затем вызов
   ensure_console_streams(), и в исходнике вызов ensure встречается раньше
   создания uvicorn.Config;
4) контракт импорта: import/reload orch.app при sys.stdout=None не падает и
   НЕ меняет стримы (no side effects at module level) — чинит только вызов
   ensure_console_streams().
"""

from __future__ import annotations

import ast
import importlib
import io
import sys

import pytest
import uvicorn

from conftest import SRC_DIR

APP_PATH = SRC_DIR / "orch" / "app.py"


async def _dummy_asgi_app(scope, receive, send):
    """Простой async callable; configure_logging() его не вызывает."""
    pass


def _orch_app():
    import orch.app

    return orch.app


class TestEnsureConsoleStreams:
    """Спека п.1: поведение ensure_console_streams() из orch.app."""

    def test_none_streams_replaced_with_isatty_streams(self, monkeypatch):
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)

        _orch_app().ensure_console_streams()

        assert sys.stdout is not None
        assert sys.stderr is not None
        assert callable(sys.stdout.isatty) and sys.stdout.isatty() is False
        assert callable(sys.stderr.isatty) and sys.stderr.isatty() is False

    def test_repeated_call_is_idempotent(self, monkeypatch):
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)

        app = _orch_app()
        app.ensure_console_streams()
        first_out, first_err = sys.stdout, sys.stderr
        app.ensure_console_streams()

        assert sys.stdout is first_out, "повторный вызов подменил stdout"
        assert sys.stderr is first_err, "повторный вызов подменил stderr"

    def test_existing_streams_are_not_replaced(self, monkeypatch):
        sentinel_out = io.StringIO()
        sentinel_err = io.StringIO()
        monkeypatch.setattr(sys, "stdout", sentinel_out)
        monkeypatch.setattr(sys, "stderr", sentinel_err)

        _orch_app().ensure_console_streams()

        assert sys.stdout is sentinel_out
        assert sys.stderr is sentinel_err


class TestUvicornConfigureLoggingRegression:
    """Спека п.2: сам баг (synthetic repro) и его фикс через ensure_console_streams()."""

    def test_configure_logging_crashes_when_stdout_is_none(self, monkeypatch):
        # Контроль: без ensure тест реально ловит баг. В uvicorn 0.54 уже сам
        # Config.__init__ зовёт configure_logging(), поэтому падает вся цепочка
        # uvicorn.Config(...).configure_logging() — ValueError от dictConfig.
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)

        with pytest.raises(ValueError, match="Unable to configure formatter"):
            uvicorn.Config(_dummy_asgi_app, log_level="warning").configure_logging()

    def test_ensure_console_streams_prevents_the_crash(self, monkeypatch):
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)

        _orch_app().ensure_console_streams()

        # не падает: DefaultFormatter видит isatty()==False на заглушке
        uvicorn.Config(_dummy_asgi_app, log_level="warning").configure_logging()
        assert sys.stdout is not None
        assert sys.stderr is not None


class TestAppSourceOrder:
    """Спека п.3: AST-проверки src/orch/app.py (фикс на месте, в правильном порядке)."""

    @staticmethod
    def _parse_app():
        return ast.parse(APP_PATH.read_text(encoding="utf-8"), filename=str(APP_PATH))

    def test_ensure_console_streams_defined_at_module_level(self):
        tree = self._parse_app()
        module_functions = {
            node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert "ensure_console_streams" in module_functions
        assert "main" in module_functions

    def test_main_captures_windowed_flag_then_calls_ensure_console_streams(self):
        tree = self._parse_app()
        main_fn = next(
            node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"
        )
        body = main_fn.body
        # docstring, если есть, не считается оператором
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            body = body[1:]
        assert len(body) >= 2, "main() короче ожидаемого?"
        first, second = body[0], body[1]
        # 1) флаг windowed захватывается ДО ensure: подмена стримов сотрёт
        #    признак windowed-exe (sys.stderr is None)
        assert isinstance(first, ast.Assign), (
            f"первый statement main() — не захват windowed: {ast.unparse(first)}"
        )
        unparsed = ast.unparse(first)
        assert unparsed.startswith("windowed ="), unparsed
        assert "sys.stderr is None" in unparsed or "sys.stdout is None" in unparsed, unparsed
        # 2) следом — ensure_console_streams() без аргументов
        assert isinstance(second, ast.Expr) and isinstance(second.value, ast.Call), (
            f"второй statement main() — не вызов ensure_console_streams(): {ast.unparse(second)}"
        )
        call = second.value
        assert isinstance(call.func, ast.Name) and call.func.id == "ensure_console_streams"
        assert not call.args and not call.keywords, "ensure_console_streams() вызывается без аргументов"

    def test_ensure_call_precedes_uvicorn_config_in_source(self):
        tree = self._parse_app()
        ensure_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "ensure_console_streams"
        ]
        uvicorn_config_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "Config"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "uvicorn"
        ]
        assert ensure_calls, "вызов ensure_console_streams() не найден в app.py"
        assert uvicorn_config_calls, "создание uvicorn.Config(...) не найдено в app.py"
        first_ensure_line = min(node.lineno for node in ensure_calls)
        first_config_line = min(node.lineno for node in uvicorn_config_calls)
        assert first_ensure_line < first_config_line, (
            f"ensure_console_streams() (line {first_ensure_line}) должна идти раньше "
            f"uvicorn.Config (line {first_config_line})"
        )


class TestImportContract:
    """Спека п.4: import orch.app при sys.stdout=None не падает и не трогает стримы.

    Контракт: модуль не имеет side effects при импорте — ensure_console_streams()
    вызывается только из main(), поэтому после import/reload стримы остаются None,
    а явный вызов ensure_console_streams() их чинит.
    """

    def test_fresh_import_with_none_streams_has_no_side_effects(self, monkeypatch):
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)
        sys.modules.pop("orch.app", None)

        module = importlib.import_module("orch.app")  # не падает при None-стримах

        assert sys.stdout is None, "module level не должен менять sys.stdout"
        assert sys.stderr is None, "module level не должен менять sys.stderr"
        assert callable(module.ensure_console_streams)
        assert callable(module.main)

        module.ensure_console_streams()
        assert sys.stdout is not None and sys.stdout.isatty() is False
        assert sys.stderr is not None and sys.stderr.isatty() is False

    def test_reload_with_none_streams_has_no_side_effects(self, monkeypatch):
        module = _orch_app()
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)

        reloaded = importlib.reload(module)  # не падает при None-стримах

        assert sys.stdout is None, "reload не должен менять sys.stdout (ensure только в main)"
        assert sys.stderr is None, "reload не должен менять sys.stderr (ensure только в main)"

        reloaded.ensure_console_streams()
        assert sys.stdout is not None and sys.stdout.isatty() is False
        assert sys.stderr is not None and sys.stderr.isatty() is False
