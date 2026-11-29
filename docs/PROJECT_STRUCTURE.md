# Структура проекта Remote Harness MCP (`Antigravity-mash`)

> Актуальный каталог директорий и файлов репозитория `v0.7.4` с описанием их назначения. Обновлено после укрепления безопасности и удаления устаревшего legacy-стека (`google.antigravity`, `ops/funnel`, `ops/live-usb`, `templates`, `vendor/superpowers`, `.agents`, `docs/team`, `docs/reddit`).

---

## 1. Корень репозитория (`/`)

| Файл | Что содержит и для чего нужен |
| :--- | :--- |
| `gateway.py` | Облачный/VPS-шлюз MCP: терминирует HTTPS/SSE (`/sse`, `/mcp`), держит WebSocket-туннели к узлам, хранит SHA-256 хеши токенов, маршрутизирует публичные шары и монтирует веб-кабинет `/account`. |
| `install.sh` | Универсальный установщик для Linux, macOS и Android/Termux: скачивает модули узла, настраивает Tailscale Funnel / туннель, автозапуск (`systemd`/`launchd`) и CLI `rhm`. |
| `install.ps1` | Установщик для Windows (PowerShell, UTF-8 BOM): находит реальный Python (отсеивая алиас Windows Store), разворачивает узел, службу (`-AdminService` в `%ProgramFiles%` с ACL), автозапуск, трей и watchdog. |
| `install-gui.ps1` | Графический мастер установки для Windows (WinForms, двуязычный RU/EN) с выбором режима, директории и проверкой узла. |
| `install-gui.strings.json` | Локализация (EN/RU) текстовых строк графического установщика `install-gui.ps1`. |
| `install-gui.cmd` | Тонкая `.cmd`-обёртка для запуска `install-gui.ps1` двойным кликом. |
| `build-installer-exe.ps1` | Сборщик однофайлового установщика `RemoteHarnessMCP-Setup-<ver>.exe` (упаковывает `core/`, `ops/`, `skills/` и скрипты в C#-лаунчер через штатный `csc.exe`). |
| `deploy_gateway.sh` | Скрипт деплоя и обновления `gateway.py`, nginx-конфигов и статики установщиков на VPS-шлюзе (через изолированный `mktemp` staging в `/root`). |
| `run_tests_windows.ps1` | Локальный раннер тестового сьюта на Windows (поднимает `.win-test-deps/` и гоняет `pytest`). |
| `package.json` | Манифест npm-пакета `remote-harness-mcp`: версия, список публикуемых файлов и бинарные точки входа (`remote-harness-mcp`, `gemini-computer-use`, `rhm`). |
| `VERSION` | Текстовый маркер текущей версии релиза (`0.7.4`, источник истины — `core/version.py`). |
| `requirements-menu.txt` | Опциональные зависимости консольного меню `rhm` (рендеринг QR-кода). |
| `pytest.ini` | Конфигурация `pytest` для локального и CI-прогона. |
| `.gitignore` / `.dockerignore` / `.npmignore` / `.gitattributes` | Исключения для Git (включая `_scratch/`, `dist/`, `.win-test-deps/`), Docker-сборки, npm-пакета и фиксация LF-переводов строк для shell-скриптов. |
| `.gitleaks.toml` | Правила сканера секретов Gitleaks для CI (с `condition = "AND"` для публичного OAuth Device Flow клиента). |
| `LICENSE` | Лицензия MIT. |
| `README.md` / `README_RU.md` | Основная документация проекта на английском и русском языках. |

---

## 2. Ядро узла (`core/`)

Весь рантайм узла строится на **Python 3.8+ stdlib** (единственная внешняя runtime-зависимость туннельного агента — `websockets`).

### 2.1. Транспорт, MCP-инструменты и передача данных
| Файл | Назначение |
| :--- | :--- |
| `core/__init__.py` | Инициализация пакета `core`. |
| `core/agent.py` | Туннельный клиент узла: держит WebSocket-соединение к `gateway.py`, принимает JSON-RPC вызовы и пробрасывает их в `mcp_tools`. |
| `core/server.py` | Автономный (standalone) HTTP/SSE/MCP-сервер узла для прямого подключения (например, через Tailscale Funnel без VPS-моста). |
| `core/mcp_tools.py` | Единая реализация всех 38 MCP-инструментов: `mesh_status`, `system_info`, `system_vitals`, `screen_capture`, `list_dir`, `bash_exec`, `read_file`, `read_media`, `write_file`, `edit_file`, `grep_search`, `glob_find`, `win_places`, `batch_read`, `batch_edit`, `run_script`, `fs_index`, `run_job`/`job_*`, `git_status`/`git_diff`, `fetch_url`, `mesh_update`, `node_control`, `schedule`, `goal`, `device_*`, `share_*` (включая `share_gdrive`). |
| `core/fs_search.py` | Быстрый BFS-обходчик поверх `os.scandir()` с ранним отсечением тяжёлых папок (`.git`, `node_modules`, `.cache`, `$RECYCLE.BIN`), защитой от выхода симлинков за корень и жёстким `time_budget_ms`. |
| `core/fs_index.py` | Локальный фоновый SQLite WAL + FTS5 индекс файлов (`file_index.db`) для поиска по дискам за <30 мс. |
| `core/doc_read.py` | Stdlib-извлечение текста из офисных документов `.docx`, `.xlsx`, `.pptx`, `.odt` (`zipfile` + `xml.etree.ElementTree`, с защитой от zip-бомб) для `read_media`. |
| `core/media.py` | Конвейер `read_media`: превращает локальный файл (изображение, PDF, аудио, видео, Office, текст) в MCP-блоки (`image`/`audio`/`text`) с даунскейлом, кадрами `ffmpeg`, OCR и контролем бюджета base64. |
| `core/web_share.py` | Временная публикация локального файла или директории через локальный loopback-сервер и прокси шлюза/Funnel (`share_file`, `serve_dir`, `share_list`, `unshare`). |
| `core/gdrive_transfer.py` | Передача файлов, списков файлов и каталогов в Google Drive (`_remote_harness_transfer`) через OAuth 2.0 Device Flow (`drive.file`), с чанкингом в ZIP, удалением и TTL-очисткой. |
| `core/landing.py` | HTML-страница, которую видит человек при открытии MCP-эндпоинта в браузере (инструкция подключения вместо сырого потока). |
| `core/device.py` | Сбор телеметрии и управление устройством на всех платформах (батарея, сеть, датчики, камера, микрофон, буфер обмена, PIM-данные с охраной через переключатели `MESH_DEVICE*`). |
| `core/vitals.py` | Высокоуровневая обёртка метрик CPU/RAM/диска/uptime поверх платформенных бэкендов. |

### 2.2. Настройки, безопасность, обновления и обслуживание узла
| Файл | Назначение |
| :--- | :--- |
| `core/version.py` | Единый источник версии узла (`__version__`) и `REPO_SLUG`. |
| `core/domain.py` | Единая точка разрешения публичного домена шлюза (env → файл домена → дефолт). |
| `core/paths.py` | Единая точка разрешения runtime-каталогов (`~/.config/remote-harness-mcp`, `~/.cache/...`) с обратной совместимостью со старым именем `antigravity-mesh`. |
| `core/tls.py` | Построение доверенного TLS-контекста (системное хранилище / `truststore` / `certifi` / `MESH_CA_BUNDLE`). |
| `core/settings.py` | Чтение/запись переключателей узла (`access_mode`, `paused`, `workspace`, `sandbox`, `remote_control`) с проверкой прав актора и единой записью аудита. |
| `core/control.py` | Локальное управление паузой, режимом `read_only`, песочницей и `remote_control`. |
| `core/policies.py` | Защита служебных файлов Git (`is_protected_git_path`: блокировка записи в `.git/hooks`, `.git/config` и др.). |
| `core/rekey.py` | Ротация токена устройства без переустановки узла (`python -m core.rekey`). |
| `core/sandbox.py` | Профиль изолированного контейнера (Docker/Podman) с монтированием только рабочей директории проекта. |
| `core/schedule.py` | Планировщик таймеров на узле (`after_sec`, `every_sec`, `at="HH:MM"`), переживающий окончание хода чата. |
| `core/goal.py` | Хранение долгоживущей цели сессии (`goal.json`), пробрасываемой в инструкции при переподключении. |
| `core/updater.py` | Автообновление узла из GitHub Releases с проверкой SHA-256, бэкапом и откатом. |
| `core/usage.py` | Локальный журнал вызовов (`usage.jsonl`, только метаданные без пейлоада, с ротацией). |
| `core/menu.py` | Консольное меню `rhm` (статус, QR-код, смена режима/папки, логи, одноразовые CLI-подкоманды). |
| `core/web_settings.py` | Локальная веб-панель настроек узла (`rhm --web`) — браузерный аналог `rhm`. |
| `core/termux.py` | Алиас совместимости для `core/platforms/android/termux.py`. |

### 2.3. Платформенный слой (`core/platforms/`)
| Путь | Назначение |
| :--- | :--- |
| `core/platforms/__init__.py` | Фабрика выбора бэкенда (`windows`, `linux`, `android`, `darwin`). |
| `core/platforms/base.py` | Базовый абстрактный контракт `PlatformBackend`. |
| `core/platforms/common.py` | Переносимые утилиты форматирования и общие помощники. |
| `core/platforms/encoding.py` | Декодирование вывода дочерних процессов (UTF-8 / OEM / ANSI). |
| `core/platforms/shell.py` | Чистая логика выбора шелла (`powershell` / `cmd.exe` / `git-bash` / `bash`). |
| `core/platforms/png.py` | Минимальный stdlib-энкодер PNG поверх `zlib`. |
| `core/platforms/raster.py` | Чтение, масштабирование и перекодирование растровых изображений для `read_media`. |
| `core/platforms/windows/__init__.py` | Бэкенд Windows (оболочка, телеметрия, обои, буфер обмена, скриншоты). |
| `core/platforms/windows/winapi.py` | Типизированные `ctypes`-прототипы Win32 (`kernel32`, `user32`, `gdi32`, `psapi`, `shell32`, `ole32`). |
| `core/platforms/windows/places.py` | Мгновенный снимок пользовательского контекста `win_places`: Known Folders (`SHGetKnownFolderPath`), stdlib-парсер `.lnk` из `Recent` и обзор дисков. |
| `core/platforms/windows/telemetry.py` | Сбор CPU/RAM/дисков/процессов напрямую через Win32 API без PowerShell/WMI. |
| `core/platforms/windows/process.py` | Проверка живости PID и остановка дерева процессов через `Toolhelp32`. |
| `core/platforms/windows/screen.py` | Снимок виртуального экрана Windows через GDI (`BitBlt` + `CreateDIBSection`). |
| `core/platforms/windows/clipboard.py` | Чтение/запись буфера обмена Windows через `user32`. |
| `core/platforms/linux/__init__.py`, `procfs.py`, `process.py`, `telemetry.py` | Нативный бэкенд Linux через `/proc` и `/sys` без внешних утилит. |
| `core/platforms/android/__init__.py`, `sysfs.py`, `telemetry.py`, `termux.py` | Нативный бэкенд Android/Termux: чтение `/proc`/`/sys` и изолированный мост к `termux-*` (с wake-lock). |
| `core/platforms/darwin/__init__.py`, `clipboard.py`, `process.py`, `screen.py`, `telemetry.py` | Нативный бэкенд macOS (`CoreGraphics`, `libproc`, pasteboard, системные метрики). |

---

## 3. Веб-кабинет аккаунта (`account/`)

Монтируется шлюзом `gateway.py` по префиксу `/account`:

| Файл | Назначение |
| :--- | :--- |
| `account/__init__.py` | Инициализация пакета `account`. |
| `account/app.py` | Веб-приложение личного кабинета: привязка устройств, управление режимами, ссылками и per-client rate limiting. |
| `account/auth.py` | Авторизация через Google OIDC (PKCE S256, `nonce`, callback, проверка ID-токена). |
| `account/config.py` | Конфигурация кабинета и валидация переменных OIDC. |
| `account/crypto.py` | Шифрование пользовательских OAuth-токенов на диске. |
| `account/db.py` | SQLite-хранилище пользователей, привязанных узлов и одноразовых auth flows (атомарное `consume_flow`, права `0600` на POSIX). |
| `account/drive.py` | Персональный коннектор к Google Drive из кабинета (управление токенами и листинг). |
| `account/sessions.py` | Подписанные cookie-сессии (`__Host-`) без зависимости от `itsdangerous`. |

---

## 4. Точки входа CLI, контейнеры и npm (`bin/`, `docker/`, `npm/`)

| Путь | Назначение |
| :--- | :--- |
| `bin/cli.js` | Основной Node-лаунчер для `npx remote-harness-mcp` / `gemini-computer-use` (строгий HTTPS на редиректах). |
| `bin/rhm`, `bin/rhm.cmd`, `bin/rhm.js` | Лаунчеры консольного меню `rhm` для POSIX, Windows CMD и npm/npx. |
| `docker/Dockerfile`, `docker-compose.yml`, `entrypoint.sh`, `README.md` | Сборка и запуск узла в непривилегированном Docker-контейнере (`USER rhm`, `cap_drop: [ALL]`, `no-new-privileges`). |
| `npm/gemini-computer-use/*` | Пакет-алиас `gemini-computer-use`, перенаправляющий установку на `remote-harness-mcp`. |
| `npm/publish-alias.sh`, `npm/publish-release.ps1` | Скрипты поэтапной публикации релизов в npm (токен через `NODE_AUTH_TOKEN`). |

---

## 5. Операционные скрипты и инфраструктура (`ops/`)

| Путь | Назначение |
| :--- | :--- |
| `ops/doctor.ps1` | Интерактивная диагностика установленного Windows-узла (туннель, Python, задачи, логи). |
| `ops/update.ps1` | Скрипт обновления Windows-узла и перезапуска процесса. |
| `ops/mesh-domain.sh` | Shell-резолвер домена проекта (согласован с `core/domain.py`). |
| `ops/windows/agent-watchdog.ps1` | Watchdog для Windows: следит за процессом агента и поднимает его при падении. |
| `ops/windows/rhm-tray.ps1` | Иконка в системном трее Windows (статус, пауза, read-only, открытие логов). |
| `ops/windows/rhm-service.ps1` | Запуск Windows-службы узла от `SYSTEM` с жёсткой проверкой абсолютного `MESH_PYTHON`. |
| `ops/windows/run-hidden.vbs` | Скрытый запуск разрешённых PowerShell-скриптов (allowlist скриптов и аргументов, полный путь к `powershell.exe`). |
| `ops/windows/README.md` | Документация по Windows-watchdog, трею и doctor. |
| `ops/nginx/remote-harness-mcp.conf`, `mesh-domain.vhost.template`, `render-domain.sh`, `README.md` | Конфигурации Nginx для шлюза (включая ограничение админских маршрутов `/v1/devices/*`) и скрипт подстановки домена. |

---

## 6. Инструменты разработки и релиза (`tools/`)

| Путь | Назначение |
| :--- | :--- |
| `tools/build-payload-zip.py` | Официальный сборщик `dist/mesh-payload-<ver>.zip` + `.sha256` для автообновления узлов. |
| `tools/build-deb.py` | Сборщик `.deb`-пакета для Debian/Ubuntu. |
| `tools/bump-version.py` | Синхронное обновление версии во всех файлах проекта. |
| `tools/installer-exe/Launcher.cs` | Исходник C#-обёртки для `RemoteHarnessMCP-Setup-*.exe` (с защитой от Zip Slip). |
| `tools/ocr_windows.py` | Скрипт локального OCR на встроенных движках Windows (`WinRT OCR`) для `read_media`. |
| `tools/probe-node.py` | Диагностический клиент для проверки живого узла через шлюз. |
| `tools/platform_check.py`, `tools/platform_check.sh` | Живая проверка Android/Termux-бэкенда прямо на телефоне. |
| `tools/capture-termux-fixtures.sh` | Снятие реальных ответов `termux-api` в `tests/fixtures/termux/`. |

---

## 7. Скиллы и CI (`skills/`, `.github/`)

| Путь | Назначение |
| :--- | :--- |
| `skills/orchestrator.md` | Актуальный системный скилл, отдаваемый моделью через инструмент `get_orchestration_skill` (правила автономности, батчинга `batch_read`/`batch_edit`, `run_script`, `fs_index`, `device_*`). |
| `.github/workflows/ci.yml` | Основной CI-пайплайн: прогон `pytest` на Ubuntu (3.11/3.13) и Windows (3.13), сборка payload-архива и `.deb`, проверка секретов `gitleaks`. |
| `.github/workflows/release.yml` | Релизный пайплайн: валидация тега, сборка артефактов/EXE/DEB, публикация релиза (`contents: write` ограничен только job `release`) и заметок из `docs/releases/`. |

---

## 8. Документация (`docs/`)

| Группа / Файлы | Содержимое |
| :--- | :--- |
| **Архитектура и гайды** | `PROJECT_STRUCTURE.md`, `PLATFORMS.md`, `MEDIA.md`, `DOMAIN.md`, `UPDATES.md`, `CI.md`, `CONTAINER.md`, `TERMUX.md`, `GUI_INSTALLER.md`, `SERVICE_ADMIN.md`, `WEB_SETTINGS.md`, `WINDOWS_TESTING.md`, `CHATGPT_CONNECT_RU.md`, `GOOGLE_OAUTH.md`, `SANDBOX_SECURITY.md`, `TLS_TRUST.md`. |
| **Релизы и визуал** | `docs/releases/v0.2.3.md` … `v0.7.4.md`, `docs/images/*` (скриншоты GUI-установщика), `docs/screenshots/*`. |
| **Исторический архив** | `docs/archive/*` (`CHANGES_AND_STATUS.md`, прошлые планы, спецификации, статьи и отчёты аудита стороннего форка). |

---

## 9. Автотесты (`tests/`)

Более 75 тестовых модулей (`1 875+` проверок), покрывающих все слои без реальной сети и без порчи окружения хоста (`conftest.py` изолирует журнал):

* **Инструменты и Windows Fast Data Layer:** `test_mcp_tools.py`, `test_fs_search.py`, `test_fs_index.py`, `test_win_places.py`, `test_batch_read.py`, `test_batch_edit.py`, `test_run_script.py`, `test_doc_read.py`, `test_read_media.py`, `test_screen_capture.py`, `test_tool_annotations.py`, `test_schedule.py`, `test_goal.py`, `test_node_control.py`, `test_web_share.py`, `test_gdrive_transfer.py`, `test_fetch_url_tls.py`.
* **Платформы и устройства:** `test_platforms.py`, `test_windows_port.py`, `test_windows_ops.py`, `test_windows_alias_guard.py`, `test_device_scenarios.py`, `test_device_tools.py`, `test_termux_adapter.py`, `test_termux_support.py`, `test_phone_payloads.py` + фикстуры `tests/fixtures/termux/*`.
* **Шлюз, безопасность и кабинет:** `test_gateway_*.py`, `test_account_*.py`, `test_security_hardening_{core,gateway,installers,ci}.py`, `test_security_audit_2026_11_19.py`, `test_server_hardening.py`, `test_server_http_gate.py`, `test_registry_hardening.py`, `test_sandbox.py`, `test_rekey.py`, `test_approvals.py`.
* **Установщики, версии и совместимость:** `test_installer*.py`, `test_installer.sh`, `test_funnel_installers.py`, `test_updater.py`, `test_deb_package.py`, `test_version_single_source.py`, `test_domain.py`, `test_domain_single_source.py`, `test_rename_compat.py`, `test_container_and_admin_service.py`, `test_menu.py`, `test_web_settings.py`, `test_tray_script.py`, `test_landing_page.py`, `test_readme_languages.py`, `test_readme_tools_sync.py`.
