# -*- mode: python ; coding: utf-8 -*-
# Сборка ZapretAuto (onedir):
#   uv run python scripts/build_exe.py
# Артефакт: dist/ZapretAuto/ZapretAuto.exe + _runtime/.
#
# PyInstaller собирает DLL и ресурсы Python/Qt в _runtime. При сборке
# поставки туда же добавляется Electron. Готовые файлы читаются напрямую.
#
# Рядом с exe ожидаются config.toml и data/ (frozen-корень — каталог exe,
# см. orch.infra.config.project_root). console=False: без чёрной консоли;
# логи в data/orch-app.log, ветки отказа показывают MessageBox.

import os
from pathlib import Path

PROJECT = Path(SPECPATH)  # noqa: F821 — SPECPATH вставляет PyInstaller при исполнении

a = Analysis(
    [str(PROJECT / "src" / "orch" / "app.py")],
    pathex=[str(PROJECT / "src")],
    binaries=[],
    datas=[
        (str(PROJECT / "packaging" / "update_helper.ps1"), "."),
        # Статика UI: api.py._static_dir() ищет <_MEIPASS>/orch/ui/static.
        (str(PROJECT / "src" / "orch" / "ui" / "static"), "orch/ui/static"),
        # Иконка трея: tray.py ищет <_MEIPASS>/assets/app.ico.
        (str(PROJECT / "assets" / "app.ico"), "assets"),
        # Тема Qt-GUI: qtui/app.py.theme_qss_path() в frozen ищет
        # <_MEIPASS>/orch/qtui/theme.qss (модуль в PYZ — рядом с ним файла нет).
        (str(PROJECT / "src" / "orch" / "qtui" / "theme.qss"), "orch/qtui"),
    ],
    hiddenimports=[
        # Страницы Qt-GUI: реестр pages/__init__.py делает __import__ по строке
        # — статический анализ PyInstaller этих модулей НЕ видит. Реестр
        # (orch.qtui.pages) импортируется в window.py, но каждый модуль
        # страницы должен быть перечислен явно.
        "orch.qtui.pages",
        "orch.qtui.pages.orchestrator",
        "orch.qtui.pages.logs",
        "orch.qtui.pages.ratings",
        "orch.qtui.pages.blocked",
        "orch.qtui.pages.locked",
        "orch.qtui.pages.strategies",
        "orch.qtui.pages.whitelist",
        "orch.qtui.pages.settings",
        "orch.qtui.pages.probes",
        "orch.qtui.pages.processes",
    ],
    hookspath=[],
    runtime_hooks=[],
    excludes=[
        # Тяжёлые Qt-модули, которые код не использует (GUI = только
        # QtCore/QtGui/QtWidgets). Метапакет pyside6 тянет -essentials
        # (в т.ч. QtQml/QtQuick) и -addons (-webengine/-pdf/-charts/...):
        # excludes гарантируют, что ничего из этого не попадёт в _runtime.
        # QtNetwork исключён безопасно: в src/ нет ни одного его импорта
        # (HTTP — через Python/uvicorn), а QtWidgets его не тянет
        # (проверено: import PySide6.QtWidgets не грузит Network-модули;
        # в rthook PyInstaller QtNetwork упоминается только как PATH для
        # OpenSSL — это не зависимость QtWidgets).
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtWebChannels",
        "PySide6.QtQml",
        "PySide6.QtQuick",
        "PySide6.QtPdf",
        "PySide6.QtDesigner",
        "PySide6.Qt3DAnimation",
        "PySide6.Qt3DCore",
        "PySide6.Qt3DExtras",
        "PySide6.Qt3DInput",
        "PySide6.Qt3DLogic",
        "PySide6.Qt3DRender",
        "PySide6.QtCharts",
        "PySide6.QtNetwork",
    ],
    noarchive=False,
)

# ---- Qt-диета binaries -----------------------------------------------------
# excludes выше режут только Python-модули (PYZ); тяжёлые Qt-DLL подтягивает
# БИНАРНЫЙ анализ плагинов, которые хуки PyInstaller собирают целыми
# категориями (зависимости найдены разбором PE-импортов pefile-ом):
#   plugins/generic/qtuiotouchplugin.dll        -> Qt6Network.dll
#   plugins/imageformats/qpdf.dll               -> Qt6Pdf.dll -> Qt6Network.dll
#   plugins/platforminputcontexts/qtvirtualkeyboardplugin.dll
#                                               -> Qt6VirtualKeyboard.dll
#                                               -> Qt6Quick/Qt6Qml* -> Qt6Network.dll
# Плагины десктопному GUI не нужны (мышь/клавиатура; PDF-экспорта нет),
# ядро (Core/Gui/Widgets) на отрезаемое НЕ ссылается — вырезаем плагины и
# осиротевшие DLL из COLLECT вручную.
_QT_STRIP = {
    "qtuiotouchplugin.dll",         # generic: тач-ввод
    "qpdf.dll",                     # imageformats: запись PDF
    "qtvirtualkeyboardplugin.dll",  # input context виртуальной клавиатуры
    "Qt6Network.dll",
    "Qt6Pdf.dll",
    "Qt6VirtualKeyboard.dll",
    "Qt6Qml.dll",
    "Qt6QmlMeta.dll",
    "Qt6QmlModels.dll",
    "Qt6QmlWorkerScript.dll",
    "Qt6Quick.dll",
}
_QT_STRIP_LOW = {name.lower() for name in _QT_STRIP}
a.binaries = [
    entry for entry in a.binaries
    if os.path.basename(entry[0]).lower() not in _QT_STRIP_LOW
]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,  # onedir: бинарники идут в COLLECT/_runtime
    contents_directory="_runtime",
    name="ZapretAuto.Backend",
    console=False,
    icon=str(PROJECT / "assets" / "app.ico"),  # иконка exe = иконка трея (ExtractIconExW)
    uac_admin=True,  # манифест requireAdministrator: winws2 нужен админ (WinDivert)
    upx=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    name="ZapretAuto",
    upx=False,
)
