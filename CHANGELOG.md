# Changelog

## feat/moderate-delete — модерируемое удаление файлов по комментарию `delete`

Новая CLI-команда `moderate_delete` для Shared Drive: пользователь помечает файл
комментарием `delete`, модератор подтверждает в Google Sheet, команда переносит
одобренные файлы **в корзину** (`trashed=true`, обратимо) и пишет отчёт.

Три подкоманды:

- `moderate_delete scan [--dry-run]` — находит файлы с комментом-триггером от
  доверенного круга и **идемпотентно** (ключ `file_id`+`comment_id`) добавляет
  кандидатов во вкладку `pending` Google Sheet. Папки пропускаются.
- `moderate_delete apply [--apply]` — **dry-run по умолчанию**; с `--apply`
  переносит в корзину только строки со `status=pending` и `approve ∈ {yes, да}`,
  пишет отчёт (вкладка `deleted` + CSV) и журнал. Метаданные дат берутся **до**
  удаления; папки и файлы без `canTrash` пропускаются (`no_access`); лимит
  `max_per_run`.
- `moderate_delete report` — пересобирает CSV-отчёт из вкладки `deleted`.

### Круг доверия автора коммента

- **best-effort (по умолчанию):** фильтр по `displayName` (`allowed_commenter_names`)
  + человеческий гейт колонкой `approve`. Без внешних API.
- **строгий домен (опционально, флаг `use_activity_api`):** реальный email автора
  конкретного коммента резолвится через **Drive Activity API v2** (матч
  `legacyCommentId`/`legacyDiscussionId`) → **People API** → домен сверяется с
  `allowed_commenter_domains`. **Fail-closed:** любой нерезолв/ошибка API →
  кандидат исключается, scan не падает. При `use_activity_api=false` — ноль
  вызовов Activity/People.

### Требуется настройка оператором (только для строгого режима)

Включить **Drive Activity API** + **People API** в проекте; выдать сервис-аккаунту
domain-wide delegation со scopes `drive.activity.readonly` + `directory.readonly`
(через `delegated_user`). Comments API не отдаёт email автора, поэтому строгий
путь возможен только так; внешние/нерезолвнутые авторы и триггеры-реплаи
исключаются.

### Архитектурные решения

- **Без новых pip-зависимостей** — всё на уже имеющемся `google-api-python-client`.
- Sheets — **raw Sheets API v4**, изолирован за узким интерфейсом в
  `sheets_client.py` (заменяемо на gspread позже без правок команды).
- Новые OAuth-scopes (`spreadsheets`, `drive.activity.readonly`,
  `directory.readonly`) **изолированы** в своих сервисах; существующий scope
  `drive` не изменён.

### Изменения по файлам

**Новый код (`src/drive_audit/`)**

| Файл | Кратко |
|------|--------|
| `commands/moderate_delete.py` | Команда `scan`/`apply`/`report` + `run_moderate_delete`; dry-run-by-default `apply`, идемпотентный сбор, skip папок, `max_per_run`, отчёт, строгий доменный фильтр |
| `sheets_client.py` | Изолированный raw Sheets v4 клиент (вкладки `pending`/`deleted`): `ensure_tabs`/`read_pending`/`upsert_pending`/`update_status`/`append_deleted` |
| `drive_activity.py` | Строгий домен: сервисы Activity v2 + People v1 и `CommenterDomainResolver` (Activity-матч → People → домен, fail-closed, кэширование, пагинация) |

**Изменённый код (`src/drive_audit/`)**

| Файл | Кратко |
|------|--------|
| `drive_files.py` | Новые методы `list_comments` (плоский список comments+replies, reply по своему id) и `trash_file` (`files.update trashed=true`, `supportsAllDrives`) |
| `google_client.py` | Facade-обёртки `list_comments`/`trash_file` + записи в `__all__` |
| `model.py` | Dataclass `ModerateDeleteConfig` (+ поля `use_activity_api`, `allowed_commenter_domains`) |
| `config_loader.py` | `build_moderate_delete_config` — чтение блока `commands.moderate_delete` с дефолтами |
| `commands/__init__.py` | Регистрация команды: `COMMAND_REGISTRY`, `COMMAND_LOG_FILES`, argparse-сабпарсер с `action {scan,apply,report}` и флагами `--dry-run`/`--apply` |

**Тесты (`tests/`)**

| Файл | Кратко |
|------|--------|
| `test_moderate_delete.py` | Команда + Sheets-клиент: идемпотентность, безопасность `apply` (dry-run ничего не пишет, только approve=yes/да, даты до удаления, skip папок/`no_access`, `max_per_run`), строгий режим, fail-closed |
| `test_drive_activity.py` | `CommenterDomainResolver` и сервисы: матч `legacyCommentId`/`legacyDiscussionId`, пагинация, primary-email, кэш, fail-closed на ошибки Activity/People, исключение триггера-реплая |
| `test_drive_files.py` | `list_comments` (флэт+пагинация) и `trash_file` |
| `test_google_client.py` | Facade-обёртки `list_comments`/`trash_file` |
| `test_config_loader.py` | `build_moderate_delete_config` — дефолты и переопределения (вкл. `use_activity_api`/`allowed_commenter_domains`) |

**Документация и конфиг**

| Файл | Кратко |
|------|--------|
| `README.md` | Раздел про `moderate_delete` (scan/apply/report) и строгий доменный режим |
| `skills/google-drive-access/references/moderate-delete.md` | EN-runbook команды: входы, схема Sheet, конфиг, строгий режим, Cloud-настройка |
| `skills/google-drive-access/SKILL.md` | Строка в Quick Reference |
| `AGENTS.md` | Описание новых модулей `sheets_client.py` / `drive_activity.py` в Core Modules |
| `data/config.example.yml` | Блок `commands.moderate_delete` (`sheet_id`, триггер, домены/имена, `use_activity_api`, `max_per_run`, `report_csv`) + комментарий по Cloud-настройке |

**Инструментарий и планы**

| Файл | Кратко |
|------|--------|
| `pyproject.toml` | `pythonpath = ["src", "."]` — чинит сборку тестов под документированной командой `pytest` |
| `.gitignore` | Игнор рабочих артефактов `.ralphex*` |
| `docs/plans/20260621-moderate-delete.md` | План реализации MVP (ralphex) |
| `docs/plans/completed/20260621-moderate-delete-strict-domain.md` | План строгого доменного фильтра (ralphex) |

### Качество

- `pytest` (документированная команда) — **200 passed**; покрытие новых модулей
  `drive_activity.py` 100%, `moderate_delete.py` 96%, `sheets_client.py` 96%.
- `black` / `isort` — чисто.
- Существующие scope `drive`/`spreadsheets` не изменены; новых pip-зависимостей нет.
