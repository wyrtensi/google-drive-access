# Модерируемое удаление по комментарию «delete» (moderate_delete)

## Overview

Новая CLI-команда `moderate_delete` с двумя действиями: `scan` собирает файлы, в комментариях которых стоит «delete» от доверенного круга, в Google Sheet (вкладка `pending`); `apply` удаляет одобренные (`approve=yes`) в корзину (`trashed=true`, обратимо) и пишет отчёт. Третье действие `report` (опционально) пересобирает CSV-отчёт из вкладки `deleted`.

Зафиксированные решения: круг доверия — best-effort по `displayName` (`allowed_commenter_names`) + человеческий гейт колонкой `approve`, без Activity/People API и без нового OAuth-scope сверх `drive`; Sheets — raw Sheets API (scope `spreadsheets`), изолированный за узким интерфейсом в `sheets_client.py` (без зависимости gspread); действие — в корзину; dry-run по умолчанию у `apply`.

## Context

- Files involved (modify):
  - `src/drive_audit/drive_files.py` — методы `list_comments`, `trash_file`
  - `src/drive_audit/google_client.py` — facade-обёртки + `__all__`
  - `src/drive_audit/model.py` — dataclass `ModerateDeleteConfig`
  - `src/drive_audit/config_loader.py` — `build_moderate_delete_config`
  - `src/drive_audit/commands/__init__.py` — регистрация в `COMMAND_REGISTRY`, `COMMAND_LOG_FILES`, argparse-сабпарсер
  - `data/config.example.yml` — блок `commands.moderate_delete`
  - `README.md`, `skills/google-drive-access/SKILL.md`
- Files involved (create):
  - `src/drive_audit/sheets_client.py` — `get_sheets_service` + узкий клиент `read_pending/upsert_pending/update_status/append_deleted/ensure_tabs`
  - `src/drive_audit/commands/moderate_delete.py` — `scan`/`apply`/`report` + `run_moderate_delete`
  - `tests/test_moderate_delete.py`, дополнения в `tests/test_drive_files.py`, `tests/test_config_loader.py`
  - `data/use-cases/moderate_delete.md` (RU), `skills/google-drive-access/references/moderate_delete.md` (EN)
- Related patterns:
  - dry-run по умолчанию + `--apply`-семантика — `commands/delete_empty_folders.py`
  - построение пути/`location` и `mime_type` — `scanner.build_file_tree(raw_files, config)`
  - конфиг-builder — `config_loader.build_share_file_config`; чтение блока команды — `config_data["commands"]["<name>"]`
  - CSV-экспорт (UTF-8, fieldnames) — `export_csv.save_files_csv`
  - тесты с monkeypatch-фейками сервиса — `tests/test_commands.py`, `tests/test_drive_files.py`
- Dependencies: новых пакетов нет (raw Sheets API через уже имеющийся `google-api-python-client`); требуется добавить scope `https://www.googleapis.com/auth/spreadsheets` только для sheets-сервиса.

## Development Approach

- **Testing approach**: Regular (код, затем тесты) — кроме методов Google API, где сначала пишем фейки.
- Каждая задача завершается полностью (код + тесты зелёные) до перехода к следующей.
- **CRITICAL: каждая задача включает новые/обновлённые тесты.**
- **CRITICAL: все тесты проходят перед началом следующей задачи (`pytest`).**
- Идемпотентность scan и безопасность apply покрываются тестами явно.
- Анонимизация в доках: только плейсхолдеры `<GOOGLE_SHEET_ID>`, `user@example.com` и т.п.

## Implementation Steps

### Task 1: Drive API — list_comments и trash_file

**Files:**
- Modify: `src/drive_audit/drive_files.py`
- Modify: `src/drive_audit/google_client.py`
- Modify: `tests/test_drive_files.py`

- [x] `DriveFiles.list_comments(file_id)` — `service.comments().list(fileId=..., includeDeleted=False, fields="comments(id,content,author/displayName,createdTime,replies(id,content,author/displayName,createdTime))")` с пагинацией; вернуть плоский список «комментарий + реплаи» вида `{comment_id, content, author_display_name, created_time}`
- [x] `DriveFiles.trash_file(file_id)` — `service.files().update(fileId=file_id, body={'trashed': True}, supportsAllDrives=True, fields="id, trashed")`
- [x] facade-обёртки `list_comments`/`trash_file` в `google_client.py` + добавить в `__all__`
- [x] тесты: фейковый `service` (как в `test_drive_files.py`), проверить тело запроса `trashed=True`+`supportsAllDrives`, парсинг комментариев и реплаев, пагинацию
- [x] `pytest tests/test_drive_files.py tests/test_google_client.py` — должно пройти

### Task 2: Конфиг — ModerateDeleteConfig + builder

**Files:**
- Modify: `src/drive_audit/model.py`
- Modify: `src/drive_audit/config_loader.py`
- Modify: `data/config.example.yml`
- Modify: `tests/test_config_loader.py`

- [x] dataclass `ModerateDeleteConfig`: `sheet_id`, `comment_trigger="(?i)^\\s*delete\\s*$"`, `allowed_commenter_names: List[str] = []`, `scan_roots: List[str] = []`, `max_per_run: int = 200`, `report_csv: str = "deletions-report.csv"`
- [x] `build_moderate_delete_config(config_data)` — читает `config_data.get("commands", {}).get("moderate_delete", {})` с дефолтами (по образцу `build_share_file_config`)
- [x] блок `commands.moderate_delete` в `config.example.yml`; `allowed_commenter_domains`/`use_activity_api` — закомментированы как reserved (строгий путь не реализуется в MVP)
- [x] тесты builder: дефолты при пустом блоке и переопределение значений
- [x] `pytest tests/test_config_loader.py` — должно пройти

### Task 3: sheets_client.py — узкий клиент Sheets API

**Files:**
- Create: `src/drive_audit/sheets_client.py`
- Modify: `tests/test_moderate_delete.py` (создать; фейк sheets-сервиса)

- [x] `get_sheets_service(drive_config)` — `service_account.Credentials` со scope `spreadsheets` (+ `with_subject(delegated_user)`), `build("sheets", "v4", ...)` (изолированно от drive-сервиса)
- [x] класс `SheetsClient(service, sheet_id)` с методами: `ensure_tabs()` (создаёт `pending`/`deleted` с заголовками, если нет), `read_pending()` (строки как dict по заголовкам), `upsert_pending(rows)` (append по ключу `file_id`+`comment_id`, пропуская существующие ключи и строки со статусом `trashed`/`rejected`), `update_status(file_id, comment_id, status)` (write-back в `pending`), `append_deleted(rows, total)` (append в `deleted`)
- [x] колонки `pending`: `file_id, comment_id, name, path, created, modified, size, commenter, comment, link, status, approve`; `deleted`: `file_id, name, path, created, modified, deleted_at, approved_by, commenter`
- [x] тесты: in-memory фейк sheets-сервиса; идемпотентность upsert (нет дублей по ключу, пропуск `trashed`/`rejected`), маппинг заголовок→значение, write-back статуса
- [x] `pytest tests/test_moderate_delete.py` — должно пройти

### Task 4: команда scan + регистрация CLI

**Files:**
- Create: `src/drive_audit/commands/moderate_delete.py`
- Modify: `src/drive_audit/commands/__init__.py`
- Modify: `tests/test_moderate_delete.py`

- [x] `scan(service, sheets_client, drive_config, md_config, dry_run)`: `list_files` → `build_file_tree` (получить `location`/`mime_type`), фильтр по `scan_roots` (если задан — потомки указанных id; иначе весь drive), пропуск папок; для каждого файла `list_comments`, матч `comment_trigger` по содержимому, фильтр по `allowed_commenter_names` (если список непустой; иначе пропускаем фильтр и полагаемся на гейт `approve`); сбор строк-кандидатов (status=`pending`, approve пусто), `ensure_tabs` + `upsert_pending`; `dry_run` — только лог без записи
- [x] `run_moderate_delete(args, config_data, drive_config, service)` — диспетчер по `args.action`; строит `md_config` через `build_moderate_delete_config` и `SheetsClient` через `get_sheets_service`; ветка `scan`
- [x] регистрация: импорт + `COMMAND_REGISTRY["moderate_delete"]`, `COMMAND_LOG_FILES["moderate_delete"]`, сабпарсер `moderate_delete` с позиционным `action` (`scan`/`apply`/`report`), флагами `--dry-run` (scan) и `--apply` (apply)
- [x] тесты scan: матч триггера (регистр, пробелы), фильтр имён, пропуск папок, идемпотентность через фейк SheetsClient, dry-run не пишет
- [x] `pytest tests/test_moderate_delete.py` — должно пройти

### Task 5: команда apply + отчёт (+ report)

**Files:**
- Modify: `src/drive_audit/commands/moderate_delete.py`
- Modify: `tests/test_moderate_delete.py`

- [x] `apply(service, sheets_client, drive_config, md_config, apply)`: `read_pending` → строки с `status=pending` и `approve ∈ {yes, да}` (без регистра); лимит `max_per_run`; для каждой — `get_file_metadata` (fields с `createdTime,modifiedTime,name,mimeType,capabilities/canTrash`) ДО удаления; безопасность: пропуск папок и при `canTrash=false` → статус `no_access`; при `apply` — `trash_file`, успех → `update_status=trashed` + `append_deleted` (+ CSV `report_csv` в `output_dir` по образцу `save_files_csv`), ошибка → `error`; dry-run по умолчанию (только лог, как `delete_empty_folders`)
- [x] отчёт: колонки `name,path,created,modified` + служебные `file_id,deleted_at,approved_by,commenter`; итог «всего удалено N» в лог и строкой-итогом/ячейкой в `deleted`
- [x] `report` (опц.): пересобрать CSV из вкладки `deleted` (read → `save`-стиль CSV)
- [x] тесты apply: только `approve=yes` удаляются; dry-run vs `--apply`; `max_per_run`; пропуск папок/`canTrash=false`→`no_access`; даты берутся до удаления; содержимое отчёта и итог N; `report` пересобирает CSV
- [x] `pytest tests/test_moderate_delete.py` — должно пройти

### Task 6: Verify acceptance criteria

- [x] `pytest --cov=src --cov-report=term` — все тесты зелёные (156 passed)
- [x] `black src tests` и `isort src tests` — без изменений (отформатировано)
- [x] покрытие новых модулей (`sheets_client.py` 96%, `commands/moderate_delete.py` 90%) ≥ 80%

### Task 7: Update documentation

- [ ] `data/use-cases/moderate_delete.md` (RU) и `skills/google-drive-access/references/moderate_delete.md` (EN) — runbook scan/apply/report, схема Sheet, конфиг, доступ сервис-аккаунту (Editor на таблицу, роль Content manager на диске)
- [ ] строка в `skills/google-drive-access/SKILL.md` Quick Reference
- [ ] раздел в `README.md` (user-facing) + новые конфиг-ключи задокументированы в `config.example.yml`
- [ ] анонимизация: только плейсхолдеры, без реальных id/токенов/email
