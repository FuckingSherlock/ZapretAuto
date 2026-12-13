# Сборка ZapretAuto

Сборка комплекта для Windows из корня репозитория:

```powershell
uv run python scripts/build_exe.py
```

Скрипт собирает Electron, затем бэкенд через PyInstaller и публикует комплект в `dist/ZapretAuto/`.

| Путь в комплекте | Назначение |
|---|---|
| `ZapretAuto.exe` | Основной запуск приложения и открытие окна фонового экземпляра |
| `ZapretAuto.Backend.exe` | Фоновый процесс приложения |
| `config.toml` | Настройки, копируются из репозитория при первой сборке комплекта |
| `data/` | Состояние, списки и данные обучения, создаются при работе приложения |
| `_runtime/` | Библиотеки, ресурсы приложения и Electron в подкаталоге `shell/` |

Повторная сборка заменяет EXE и `_runtime/` в каталоге комплекта. Существующие `config.toml` и `data/` сохраняются. Метаданные сборки пишутся в `dist/BUILD-INFO.txt`.

План без запуска сборки показывает `--dry-run`. Ключ `--with-shell` совместим со старыми командами. Electron входит в комплект по умолчанию.

## Релиз Windows x64

```powershell
uv run python scripts/build_exe.py --release-zip
```

Для публикации прикрепите `dist/ZapretAuto-win-x64.zip` к релизу с тегом `vX.Y.Z`, где `X.Y.Z` совпадает с `[project].version` в `pyproject.toml`. Та же версия записывается в `_runtime/version.txt`. Архив содержит EXE, `_runtime/` и шаблон `config.toml` из репозитория. [GitHub Releases](https://github.com/FuckingSherlock/ZapretAuto/releases)

Для пофайловых обновлений прикрепите также все файлы из `dist/update-assets/`
к тому же релизу. Манифест описывает файлы программы и их SHA-256, а каждый
архив содержит один файл поставки. Одинаковое содержимое хранится один раз.
Запускающий `ZapretAuto.exe` входит в полный архив и используется для
восстановления незавершённых обновлений. Пофайловый манифест содержит
`ZapretAuto.Backend.exe` и файлы `_runtime/`.

ZapretAuto проверяет GitHub Releases при запуске, затем раз в 24 часа. Проверку можно запустить вручную из приложения.

Чтобы установить обновление вручную, распакуйте ZIP в отдельный каталог. Полностью завершите ZapretAuto через **Выход** в трее и замените в каталоге установки оба EXE и весь каталог `_runtime/`. Для запуска используются существующие `config.toml` и `data/`.

## Electron

```powershell
uv run python scripts/build_shell.py
```

Промежуточный комплект Electron появляется в `shell/dist-electron/win-unpacked/`. Ключ `--skip-install` пропускает `npm ci`, а `--check-only` запускает smoke-проверку собранной оболочки.

В поставляемом `config.toml` установлен режим `[gui] shell = "electron"`. Для Qt используется `shell = "qt"`, для работы без оболочки — `shell = "none"`.

## Движок

В эту поставку входит приложение ZapretAuto без отдельного движка и драйверов. Каталог совместимой установки Zapret задаётся в параметре `zapret_root` файла `config.toml`.
