# ZapretAuto

Windows-приложение для автоматического подбора и обучения стратегий Zapret.

Сборка из корня проекта

```powershell
uv run python scripts/build_exe.py
```

Для запуска откройте `dist/ZapretAuto/ZapretAuto.exe`. Папка `_runtime/`
содержит готовые компоненты приложения. Настройки находятся в `config.toml`,
пользовательские списки и данные обучения — в `data/` рядом с exe.
Подробности сборки и обновления есть в [packaging/README.md](packaging/README.md).

Для работы нужна отдельная совместимая установка Zapret. Укажите её каталог в `zapret_root` файла `config.toml`. Для сборки приложения нужны Windows x64, uv, Python 3.13+, Node.js с npm и компилятор C# из .NET Framework.

Сведения об использованных компонентах и их лицензиях: [THIRD-PARTY-NOTICES](packaging/THIRD-PARTY-NOTICES.txt) и [licenses](packaging/licenses/).
