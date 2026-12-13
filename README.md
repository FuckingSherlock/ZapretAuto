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

С версии 0.1.2 отдельная установка Zapret не нужна: ZIP содержит движок и WinDivert. Для внешнего движка задайте параметр zapret_root в config.toml. Для сборки нужны Windows x64, uv, Python 3.13+, Node.js с npm, компилятор C# из .NET Framework, Git Bash, GNU Make и Zig 0.15.2.

Сведения об использованных компонентах и их лицензиях: [THIRD-PARTY-NOTICES](packaging/THIRD-PARTY-NOTICES.txt) и [licenses](packaging/licenses/).
