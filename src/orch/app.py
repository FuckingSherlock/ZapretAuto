"""Точка входа приложения-оркестратора Zapret.

ОДИН процесс: Qt-GUI (главный поток) + сервис (worker-треды, как раньше)
+ uvicorn (тред, как раньше — остаётся для будущего «пульта», UI по HTTP
не ходит: мутации — прямые вызовы get_service() в QThreadPool-воркерах,
живые события — подписка EventBus -> Qt-сигналы, см. orch.qtui).

Это режим [gui] shell = qt (дефолт). Два других: electron — оболочка
(окно + трей) отдельным ДОЧЕРНИМ процессом (супервизор
orch.infra.shell_supervisor, общение с демоном только по HTTP,
ORCH_API_URL) и none — headless-демон без оболочки вовсе; см. п.4 ниже.

Прежний стек «внешнее окно Edge --app + ctypes-трей» удалён: каркас —
только Qt (orch.qtui: window/tray/bridge/workers/theme), browser-lifecycle
функций в файле больше нет.

Последовательность:
1. права администратора → self-relaunch;
2. single-instance (named event; «первый жив» = его API отвечает, не по окну);
3. FastAPI (uvicorn) в фоне + ожидание готовности HTTP;
4. оболочка GUI — режим [gui] shell:
   - qt (дефолт): Qt-GUI (orch.qtui.run_gui) в главном потоке: окно + трей;
     config [gui] enabled=false — без окна, только трей (серверный режим);
   - electron: оболочка (окно + трей) — ДОЧЕРНИЙ процесс демона
     (orch.infra.shell_supervisor.run_shell), общение только по HTTP
     (ORCH_API_URL); падение оболочки — перезапуск, шторм — пауза;
   - none: headless-демон (API + движок) без оболочки, выход — только
     /api/app/exit;
5. окно закрыто (крестик) → приложение ЖИВЁТ В ТРЕЕ (движок продолжает
   работать); трей/повторный запуск exe переоткрывает окно; выход —
   пункт меню трея / топбар / /api/app/exit: shutdown сервиса в воркере →
   стоп uvicorn → tray.hide() → quit → os._exit(0) (мгновенное
   освобождение single-instance события).
"""
from __future__ import annotations

import ctypes
import io
import os
import sys
import threading
import time
import traceback

import uvicorn

# Стабильное имя Windows-события: повторный запуск во время обновления
# обращается к уже работающему экземпляру под прежним названием.
SINGLE_INSTANCE_EVENT_NAME = "Local\\ZapretOrchestratorSingleInstance"
WINDOW_TITLE = "ZapretAuto"

# Выход, запрошенный из трея или через UI (/api/app/exit): главный поток
# завершает приложение штатно.
_exit_requested = threading.Event()
# Причина последнего запроса выхода (пишет _request_exit): попадает в лог
# перед os._exit(0) — после смерти процесс ничего не расскажет.
_EXIT_REASON_REF: list = ["unspecified"]

# Heartbeat страницы UI больше не управляет жизнью приложения (окно — наше,
# Qt), эндпоинт оставлен для совместимости/телеметрии — таймстамп хранится.
_HEARTBEAT_TS_REF: list = [0.0]  # monotonic-время последнего heartbeat

# Счётчик запросов «показать окно» от второго запуска exe: инкрементит
# _notify_show_request (её зовёт watcher одиночного экземпляра), читает
# Electron-оболочка через GET /api/app/show-seq (опрос: seq вырос —
# показать/поднять окно). В режиме qt то же событие дополнительно
# доставляется Qt-сигналом, счётчик остаётся общим для всех режимов.
_SHOW_SEQ_REF: list[int] = [0]


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_elevated() -> int:
    """Перезапуск себя от администратора. 0 — запустили, 1 — отказ/ошибка.

    Через winapi.shell_execute_runas (полные прототипы): ShellExecuteW
    возвращает HINSTANCE размером с указатель — дефолтный restype c_int
    обрезал старшие биты (тот же класс болезни, что и GetLastError мусор).
    """
    from orch.infra import winapi

    params = " ".join(f'"{a}"' for a in sys.argv)
    if winapi.shell_execute_runas(sys.executable, params):
        return 0
    return 1


def acquire_single_instance() -> bool:
    """True если мы первый экземпляр; named event держим до конца процесса.

    Через orch.infra.winapi (use_last_error-привязка): kernel32.GetLastError()
    из ctypes.windll возвращает мусор — thread last-error перетирается между
    CreateEventW и GetLastError, и на чистой системе guard видел 183
    (ERROR_ALREADY_EXISTS): «приложение уже запущено» при пустом старте.
    """
    from orch.infra import winapi

    created = winapi.create_event_manual_reset(SINGLE_INSTANCE_EVENT_NAME)
    if created is None:
        return False
    handle, already_exists = created
    if already_exists:
        winapi.close_handle(handle)
        return False
    # держим handle до конца процесса намеренно
    globals()["_single_instance_handle"] = handle
    return True


def load_config() -> dict:
    """Параметры бута (host/port и флаги) — единый источник orch.infra.config.

    Раньше app.py читал config.toml со своим путём (src/config.toml — в dev
    файла не было, в frozen — недоступен) и молча жил на дефолтах; теперь
    конфиг один: project_root()/config.toml (см. project_root()).
    """
    from orch.infra.config import load_config as _load_app_config

    cfg = _load_app_config()
    return {
        "zapret_root": cfg.zapret_root,
        "host": cfg.host,
        "port": cfg.port,
        "discord_restart_enabled": cfg.discord_restart_enabled,
        "auto_restart_engine_on_exit": cfg.auto_restart_engine_on_exit,
        "gui_enabled": cfg.gui_enabled,
        "gui_shell": cfg.gui_shell,
        "shell_exe": cfg.shell_exe,
        "update_repository": cfg.update_repository,
    }


def ensure_console_streams() -> None:
    """В windowed-exe (PyInstaller, console=False) sys.stdout/sys.stderr == None.

    uvicorn-форматтер при настройке логирования вызывает sys.stdout.isatty()
    и падает с AttributeError -> ValueError: Unable to configure formatter.
    Подменяем None потоком в data/orch-stderr.log: заглушка StringIO глотала
    traceback'и бесследно (диагностика «не открывается» была слепой), файл
    рядом с exe делает любой крах видимым.
    """
    if sys.stdout is None or sys.stderr is None:
        try:
            from orch.infra.config import data_dir

            # data/ может не существовать (чистый деплой/удалённый каталог):
            # без него open() падает в except и поток уходит в StringIO —
            # windowed-exe умирал бы БЕССЛЕДНО, без единой строки в логах.
            data_dir().mkdir(parents=True, exist_ok=True)
            stream = open(
                data_dir() / "orch-stderr.log",
                "a",
                buffering=1,
                encoding="utf-8",
                errors="replace",
            )
            stream.write(f"=== pid {os.getpid()} streams opened ===\n")
        except Exception:
            stream = io.StringIO()
        if sys.stdout is None:
            sys.stdout = stream
        if sys.stderr is None:
            sys.stderr = stream


def _message_box(text: str, caption: str) -> None:
    """Сообщение пользователю в windowed-exe: консоли нет, print не виден."""
    try:
        user32 = ctypes.WinDLL("user32")  # приватный инстанс: не делим прототипы
        user32.MessageBoxW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
        ]
        user32.MessageBoxW.restype = ctypes.c_int32
        user32.MessageBoxW(None, text, caption, 0x40)  # MB_ICONINFORMATION
    except Exception:
        pass


def _current_gui_shell() -> str:
    """Текущий режим GUI ([gui] shell); при любом сбое — «qt».

    Недоставленный «показать окно» хуже лишнего эмит-пути (как в
    _foreground_watcher).
    """
    try:
        from orch.infra.config import load_config as _load_cfg

        return str(_load_cfg().gui_shell)
    except Exception:
        return "qt"


def _notify_show_request(shell: str) -> int:
    """«Второй запуск exe»: инкремент seq, Qt-сигнал — только в qt-режиме.

    Возвращает новое значение счётчика. В режимах electron/none окно и трей
    живут вне процесса-демона (оболочка — дочерний процесс), Qt не трогаем:
    оболочка узнаёт о запросе опросом GET /api/app/show-seq (колбэк
    on_show_seq в create_app отдаёт _SHOW_SEQ_REF). Источник запроса —
    не только watch одиночного экземпляра, но и POST /api/app/show от
    второго экземпляра оболочки (его UIPI не пускает к повышенному первому).
    """
    _SHOW_SEQ_REF[0] += 1
    seq = _SHOW_SEQ_REF[0]
    if str(shell).strip().lower() != "qt":
        return seq
    # Эмитить Qt-сигнал из чужого треда безопасно: получатели в UI-потоке
    # получат событие queued; QApplication ещё не создан — событие дождётся
    # exec() и обработается тогда.
    from orch.qtui.app import gui_signals

    gui_signals().show_window_requested.emit()
    return seq


def _foreground_watcher() -> None:
    """Watch одиночного экземпляра: сигнал второго клика → окно на передний план.

    Окно теперь НАШЕ (Qt, MainWindow): discovery не нужен, никакой логики
    поднятия окна здесь нет — уведомляем _notify_show_request: в qt-режиме
    она эмитит Qt-сигнал хаба каркаса (gui_signals, доставка в UI-поток
    queued; self.show_and_activate показывает/поднимает окно, даже если
    оно было скрыто в трей), в electron/none — только растит счётчик
    show-seq для оболочки.

    Daemon: живёт пока работает процесс; handle закроется ОС при выходе.
    """
    from orch.infra import winapi

    handle = globals().get("_single_instance_handle")
    if not handle:
        return
    while True:
        try:
            if not winapi.wait_for_handle(int(handle), timeout_seconds=3600.0):
                continue  # таймаут без сигнала — ждём дальше
            # Режим GUI задаёт доставку: qt — Qt-сигнал каркаса,
            # electron/none — только счётчик (оболочка опрашивает
            # /api/app/show-seq). При сбое чтения конфига считаем qt —
            # недоставленный «показать окно» хуже лишнего эмит-пути.
            try:
                from orch.infra.config import load_config as _load_cfg

                shell = str(_load_cfg().gui_shell)
            except Exception:
                shell = "qt"
            _notify_show_request(shell)
            winapi.reset_event(int(handle))
        except Exception as exc:
            # watcher не должен ронять приложение ни при каком сбое, но и
            # умирать молча нельзя: причина смерти должна остаться в логах
            _stderr_log(f"FOREGROUND WATCHER DIED: {exc!r}")
            return


def _http_alive(url: str) -> bool:
    """True если локальный API отвечает (любой HTTP-статус). Прокси игнорируются."""
    import urllib.error
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        opener.open(url, timeout=1.0)
        return True
    except urllib.error.HTTPError:
        return True  # сервер отвечает — он жив
    except Exception:
        return False


def _acquire_becoming_first(wait_seconds: float = 10.0, api_port: int | None = None) -> bool:
    """Single-instance acquire с ожиданием смерти предыдущего экземпляра.

    Окно исчезает мгновенно, а процесс может ещё секунд-пять жить в
    шатдауне (стоп движка): мгновенный повторный запуск при этом ловил
    «уже запущено» и молча гас — пользователь видел «не открывается».
    Если событие исчезло за окно ожидания — стартуем первыми. False = реально
    живой второй экземпляр.

    «Первый жив» определяется по ЕГО API (ревью Mistral Large): окно может
    законно отсутствовать месяцами — приложение живёт в трее с закрытым
    окном; ранее проверка «событие живо И окна нет = шатдаун» вела второй
    экземпляр к десятисекундному зависанию при каждом клике по exe при
    свёрнутом-в-трей первом.
    """
    if acquire_single_instance():
        return True

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        time.sleep(0.25)
        if acquire_single_instance():
            return True  # первый умер за время ожидания — мы первые
        if api_port is not None and _http_alive(f"http://127.0.0.1:{api_port}/api/status"):
            # Первый жив (API отвечает): второй клик должен мгновенно
            # переоткрыть его окно, а не висеть.
            return False
    return False


def _wait_http_ready(url: str, timeout_seconds: float = 20.0) -> bool:
    """Ждёт, пока локальный API начнёт отвечать. Прокси игнорируются (127.0.0.1).

    Любой HTTP-ответ (включая 4xx/5xx) означает, что сервер поднялся; окно
    приложения не должно открываться раньше — иначе пользователь видит
    страницу «не удаётся получить доступ к сайту».
    """
    import urllib.error
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            opener.open(url, timeout=2.0)
            return True
        except urllib.error.HTTPError:
            return True  # сервер отвечает — он жив
        except Exception:
            time.sleep(0.25)
    return False


def _request_heartbeat() -> None:
    """Колбэк POST /api/app/heartbeat: страница UI жива (телеметрия)."""
    _HEARTBEAT_TS_REF[0] = time.monotonic()


def _stderr_log(message: str) -> None:
    """Лог в stderr (orch-stderr.log в windowed-exe), не роняющий процесс.

    Инструментация путей выхода: сама попытка залогировать не должна стать
    причиной смерти (например, диск недоступен) — глотаем свой сбой.
    """
    try:
        print(f"[pid {os.getpid()}] {message}", file=sys.stderr, flush=True)
    except Exception:
        pass


def _exit_stack_tail(frames: int = 12) -> str:
    """Хвост стека текущего потока (точка вызова выхода для диагностики)."""
    try:
        return "".join(traceback.format_stack()[-frames:]).rstrip()
    except Exception:
        return "<stack unavailable>"


def _log_exit_reason(reason: str) -> None:
    """Единая точка журналирования запроса выхода.

    Пишет и в stderr (греп-able в data/orch-stderr.log), и в orch-логгер
    (data/orch-app.log) — какой-то из них переживёт инцидент.
    """
    message = f"APP EXIT: reason={reason}; stack=\n{_exit_stack_tail()}"
    _stderr_log(message)
    try:
        from orch.infra.logger import log

        log(message, "ERROR", "app-exit")
    except Exception:
        pass  # orch-логгер недоступен (ранний старт/сбой импорта) — stderr уже есть


def _request_exit(reason: str = "unspecified") -> None:
    """Колбэк для /api/app/exit и трея «Выход»: штатное закрытие через главный поток."""
    _log_exit_reason(reason)
    _EXIT_REASON_REF[0] = reason
    _exit_requested.set()
    # Штатный путь выхода — через Qt: gui_signals().quit_requested приходит
    # из HTTP-треда (queued в UI-поток), _begin_shutdown в orch.qtui.app
    # гасит сервис в воркере, останавливает uvicorn и зовёт quit().
    try:
        from orch.qtui.app import gui_signals

        gui_signals().quit_requested.emit(str(reason))
    except Exception as exc:
        # Qt-хаб недоступен (ранний старт/сбой импорта) — окно loop'а нет,
        # main() всё равно дойдёт до страховки os._exit по _exit_requested.
        _stderr_log(f"APP EXIT: quit-сигнал в Qt не доставлен ({exc!r}) — страховка main()")


def _engine_running() -> bool:
    """Единый источник статуса движка для трея (и страница, и трей читают его)."""
    try:
        from orch.service.commands import get_service

        return bool(get_service().status()["running"])
    except Exception:
        return False


def main() -> int:
    windowed = sys.stderr is None  # ДО ensure_console_streams: признак windowed-exe
    ensure_console_streams()
    _stderr_log(f"APP START: pid={os.getpid()}, args={sys.argv[:3]}")
    # 1. права администратора: named events Global\winws2_sig_* и WinDivert требуют админа
    if os.name == "nt" and not is_admin():
        code = relaunch_elevated()
        if code:
            print("Требуются права администратора: подтвердите запрос.", file=sys.stderr)
            if windowed:
                _message_box(
                    "Требуются права администратора: подтвердите запрос.",
                    WINDOW_TITLE,
                )
        return code

    # Конфиг раньше acquire: порту API нужен «первый жив?»-пинг
    cfg = load_config()
    host, port = cfg["host"], int(cfg["port"])

    if os.name == "nt":
        print(f"[pid {os.getpid()}] acquiring (windowed={windowed})", file=sys.stderr, flush=True)
        if not _acquire_becoming_first(api_port=port):
            # Живой первый экземпляр: переоткрываем его окно (может быть
            # закрыто — приложение в трее).
            from orch.infra import winapi

            print("Приложение уже запущено (second instance).", file=sys.stderr)
            if not winapi.notify_running_instance(SINGLE_INSTANCE_EVENT_NAME) and windowed:
                _message_box(
                    "Приложение уже запущено (второй экземпляр запустить нельзя).",
                    WINDOW_TITLE,
                )
            return 0

        threading.Thread(target=_foreground_watcher, name="orch-foreground", daemon=True).start()

    # 2. активация layout для core/infra (синглтон провайдера путей)
    from orch.infra import layout as layout_mod

    layout_mod.activate(zapret_root=cfg["zapret_root"])

    # 3. сервис и API (create_app подхватывает singleton-сервис, читающий этот же конфиг)
    from orch.service.api import create_app
    from orch.service.updates import UpdateChecker, build_version

    update_checker = UpdateChecker(str(cfg.get("update_repository", "")), build_version())
    from pathlib import Path
    from orch.service.delta_update import DeltaUpdater

    backend = Path(sys.executable)
    delta_updater = None
    if (getattr(sys, "frozen", False)
            and backend.name.casefold() == "zapretauto.backend.exe"
            and backend.with_name("ZapretAuto.exe").is_file()):
        delta_updater = DeltaUpdater(str(cfg.get("update_repository", "")), backend.parent, update_checker)
    app = create_app(
        on_exit=_request_exit,
        on_heartbeat=_request_heartbeat,
        on_show_seq=lambda: _SHOW_SEQ_REF[0],
        on_show_request=lambda: _notify_show_request(_current_gui_shell()),
        update_checker=update_checker,
        delta_updater=delta_updater,
    )
    uvicorn_server = uvicorn.Server(
        uvicorn.Config(app, host=host, port=port, log_level="warning", loop="asyncio")
    )

    def _serve_api() -> None:
        """Обёртка uvicorn run(): смерть API-потока не должна быть тихой."""
        try:
            uvicorn_server.run()
        except Exception as exc:
            _stderr_log(f"API THREAD EXITED: exception={exc!r}")
        finally:
            # serve вернулся (в т.ч. с исключением) — API больше не отвечает
            _stderr_log("API THREAD EXITED (serve returned)")

    api_thread = threading.Thread(target=_serve_api, name="orch-api", daemon=True)
    api_thread.start()

    url = f"http://{host}:{port}/"
    if not _wait_http_ready(url):
        message = (
            f"Локальный API не поднялся на {url} за 20 c. Приложение закрывается. "
            "Подробности — в data\\orch-stderr.log рядом с exe."
        )
        print(message, file=sys.stderr, flush=True)
        if windowed:
            _message_box(message, WINDOW_TITLE)
        return 1

    # Проверка живёт в демоне и не задерживает открытие окна.
    try:
        update_checker.start()
    except RuntimeError as exc:
        _stderr_log(f"Не удалось запустить проверку обновлений: {exc}")

    # 4. Оболочка GUI — режим [gui] shell = qt | electron | none:
    # - qt: прежний путь, Qt-GUI в главном потоке (orch.qtui.run_gui):
    #   окно + трей; exec() держит главный поток до штатного выхода
    #   (трей «Выход»/топбар//api/app/exit → service.shutdown в воркере →
    #   стоп uvicorn → tray.hide() → quit()); [gui] enabled=false — без
    #   окна, только трей (серверный режим);
    # - electron: супервизор дочернего процесса оболочки
    #   (orch.infra.shell_supervisor.run_shell) — передаёт ей ORCH_API_URL,
    #   перезапускает при падении; выход демона гасит дерево процесса;
    # - none: headless — никакого окна/оболочки, выход только по
    #   /api/app/exit (цикл wait ниже, поток не держим).
    gui_shell = str(cfg.get("gui_shell", "qt")).strip().lower()

    def _stop_uvicorn() -> None:
        # Мягкий стоп uvicorn-треда: serve() вернётся по should_exit.
        uvicorn_server.should_exit = True

    try:
        if gui_shell == "electron":
            from orch.infra.shell_supervisor import resolve_shell_command, run_shell

            command, shell_cwd = resolve_shell_command(str(cfg.get("shell_exe", "")))
            print(
                f"[pid {os.getpid()}] api ready on {url}, запускаю Electron-оболочку: {command}",
                file=sys.stderr,
                flush=True,
            )
            run_shell(
                _exit_requested,
                url,
                command=command,
                cwd=shell_cwd,
                log=_stderr_log,
            )
        elif gui_shell == "none":
            print(
                f"[pid {os.getpid()}] api ready on {url}, headless (shell=none), жду /api/app/exit",
                file=sys.stderr,
                flush=True,
            )
            while not _exit_requested.wait(1.0):
                pass
        else:
            from orch.qtui.app import run_gui

            print(
                f"[pid {os.getpid()}] api ready on {url}, запускаю Qt-GUI",
                file=sys.stderr,
                flush=True,
            )
            run_gui(
                url,
                show_window=bool(cfg.get("gui_enabled", True)),
                stop_uvicorn=_stop_uvicorn,
            )
    except Exception as exc:
        # Краш каркаса не должен прятать причину: стек в лог и в страховку.
        _stderr_log(f"GUI SHELL EXITED: exception={exc!r}\n{_exit_stack_tail(20)}")
    finally:
        update_checker.stop()
        # 5. страховка выхода: штатный shutdown идёт в воркере ДО quit()
        # (orch.qtui.app); сюда попадаем, когда он не дошёл (крах Qt до
        # exec) — добиваем напрямую; ошибки глотаем с логом, как раньше.
        try:
            from orch.service.commands import get_service

            get_service().shutdown()
        except Exception as exc:
            # Раньше глоталось молча: зависший движок-сирота после смерти
            # приложения означал именно проглоченный сбой shutdown.
            _stderr_log(f"APP EXIT: shutdown Exception: {exc!r}")
        try:
            _stderr_log(f"APP EXIT: shutdown complete, engine_running={_engine_running()}")
        except Exception:
            pass

    # Без встроенного браузера и CLR teardown мгновенный, но os._exit
    # гарантирует освобождение single-instance события сразу: мгновенный
    # перезапуск всегда стартует первыми, а не ждёт нашу смерть.
    _stderr_log(f"APP EXIT: os._exit(0), reason={_EXIT_REASON_REF[0]}")
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
