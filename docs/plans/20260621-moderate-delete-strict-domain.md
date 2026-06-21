# Расширение `moderate_delete`: строгий доменный фильтр автора delete-коммента (Approach B)

## Overview

Добавить к существующей команде `moderate_delete` опциональный строгий фильтр: проверять, что автор комментария-триггера принадлежит доверенному домену (по умолчанию `expertizeme.org`), резолвя реальный email автора конкретного коммента через Drive Activity API v2 + People API. Гейт за новым флагом `use_activity_api` (default `False`). При `False` поведение не меняется и никакие Activity/People вызовы не выполняются. При `True` + непустом `allowed_commenter_domains` кандидат попадает в Sheet только если домен автора подтверждён; нерезолвнутые/чужие авторы исключаются (строго). Без новых зависимостей, изолированные scopes, с тестами и синком документации.

## Context

- Files involved (modify):
  - `src/drive_audit/model.py` — поля `use_activity_api: bool = False`, `allowed_commenter_domains: List[str]` в `ModerateDeleteConfig` (сейчас: `sheet_id`, `comment_trigger`, `allowed_commenter_names`, `scan_roots`, `max_per_run`, `report_csv`).
  - `src/drive_audit/config_loader.py` — `build_moderate_delete_config` читает новые ключи с дефолтами.
  - `src/drive_audit/commands/moderate_delete.py` — `scan()` получает `domain_resolver=None` и применяет доменную проверку после displayName-фильтра; `run_moderate_delete` строит resolver только в строгом режиме.
  - `data/config.example.yml` — активировать `use_activity_api`/`allowed_commenter_domains` в блоке `commands.moderate_delete` (сейчас закомментированы как "reserved").
  - Доки: `data/use-cases/moderate_delete.md` (RU), `skills/google-drive-access/references/moderate-delete.md` (EN), `skills/google-drive-access/SKILL.md`, `README.md`.
- Files involved (create):
  - `src/drive_audit/drive_activity.py` — `get_activity_service`, `get_people_service`, класс `CommenterDomainResolver`.
  - `tests/test_drive_activity.py` — фейки Activity/People сервисов, тесты сервисов и resolver.
- Related patterns:
  - `src/drive_audit/sheets_client.py::get_sheets_service` — образец изолированного сервиса: `os.path.exists` → `service_account.Credentials.from_service_account_file(credentials_file, scopes=...)` → `with_subject(delegated_user)` → `build(api, version, credentials=creds)`. НЕ трогаем существующие SCOPES в `google_client.py`/`drive_client.py`.
  - `src/drive_audit/drive_files.py::list_comments` — `comment_id` для top-level = id коммента, для reply = id reply (плоский список). Это значение матчим с `legacyCommentId`/`legacyDiscussionId`.
  - `tests/test_moderate_delete.py` — `FakeSheetsService`, `DummyCreds`, `_drive_config`, `_install_drive_fakes`, `_raw_file`/`_comment`, monkeypatch `md.list_files`/`md.list_comments`. Тесты `get_sheets_service` (scope-строка, `with_subject`, `FileNotFoundError`) — образец для тестов новых сервисов.
- Dependencies: только уже имеющийся `google-api-python-client` (`googleapiclient.discovery.build`), `google-auth` (`service_account`). Новых зависимостей нет.

## Зафиксированный дизайн (из спецификации, не пересматривается)

- Mechanism = Approach B: Comments API не отдаёт email автора → имя best-effort; Drive Activity API v2 (`build("driveactivity","v2")`) `activities().query(body={"itemName":"items/<FILE_ID>", ...})` → `activities[].targets[].fileComment.{legacyCommentId,legacyDiscussionId}` (opaque, совместимы с Drive comment id) + `activities[].actors[].user.knownUser.personName` (`people/<ID>`); People API (`build("people","v1")`) `people().get(resourceName="people/<ID>", personFields="emailAddresses")` → email → домен (часть после `@`, lower).
- Новые scopes (изолированный сервис): `https://www.googleapis.com/auth/drive.activity.readonly`, `https://www.googleapis.com/auth/directory.readonly`. Существующие drive/spreadsheets scopes не изменяются.
- Нерезолв (нет активности / нет `knownUser` / нет email / нет directory-доступа) → строгий reject (кандидат не попадает в Sheet), с логом на debug/info.
- Порядок фильтрации в `scan`: trigger-regex → (если задан) `allowed_commenter_names` displayName → (если строгий режим и resolver) доменная проверка.

## Development Approach

- **Testing approach**: Regular (код, затем тесты в той же задаче). In-memory фейки, monkeypatch, без сети — по образцу `tests/test_moderate_delete.py`.
- Каждую задачу завершать полностью (код + тесты) до перехода к следующей; запускать `pytest` после каждой задачи — должно быть зелёным.
- **CRITICAL: каждая задача с кодом включает новые/обновлённые тесты.**
- **CRITICAL: все тесты зелёные перед началом следующей задачи.**
- Покрытие новых веток ≥80%. Форматирование `black src tests` и `isort src tests` — чисто.
- Анонимизация в доках/конфиге: только плейсхолдеры (`<FILE_ID>`, `<DRIVE_ID>`, `user@example.com`, `expertizeme.org` как пример домена), без реальных id/email/токенов.

## Implementation Steps

### Task 1: Новый модуль `drive_activity.py` (сервисы + CommenterDomainResolver)

**Files:**
- Create: `src/drive_audit/drive_activity.py`
- Create: `tests/test_drive_activity.py`

- [x] Определить `ACTIVITY_SCOPES = ["https://www.googleapis.com/auth/drive.activity.readonly"]` и `PEOPLE_SCOPES = ["https://www.googleapis.com/auth/directory.readonly"]`.
- [x] `get_activity_service(config: DriveConfig)` и `get_people_service(config: DriveConfig)` по образцу `get_sheets_service`: проверка `os.path.exists(config.credentials_file)` (иначе `FileNotFoundError`), `from_service_account_file(..., scopes=...)`, `with_subject(config.delegated_user)` если задан, `build("driveactivity","v2", credentials=creds)` / `build("people","v1", credentials=creds)`.
- [x] Класс `CommenterDomainResolver(activity_service, people_service)` с инъектируемыми сервисами; метод `resolve_domain(file_id, comment_id) -> Optional[str]`.
- [x] `_query_activities(file_id)`: вызывает `activity_service.activities().query(body={"itemName": f"items/{file_id}", "pageToken": ...}).execute()` с пагинацией по `nextPageToken`; кэширует результат по `file_id` (один query на файл).
- [x] Матч: по каждому `activity.targets[].fileComment`, если `legacyCommentId == comment_id` или `legacyDiscussionId == comment_id` — извлечь `actors[].user.knownUser.personName`; учитывать `primaryActionDetail.comment` для приоритета комментарийных активностей.
- [x] `_resolve_email(person_name)`: `people_service.people().get(resourceName=person_name, personFields="emailAddresses").execute()` → первый `emailAddresses[].value`; кэш `personName → email` в рамках прохода.
- [x] Домен = `email.split("@")[1].lower()`. Любая отсутствующая ступень (нет матча / нет `knownUser`/`personName` / нет email) → `None`, с `logger.debug/info` причины.
- [x] Тесты `tests/test_drive_activity.py`:
  - [x] Фейки `FakeActivityService` (`activities().query(body).execute()` отдаёт `{"activities":[...], "nextPageToken":...}`) и `FakePeopleService` (`people().get(resourceName, personFields).execute()` отдаёт `{"emailAddresses":[{"value": "..."}]}`), плюс `DummyCreds` как в существующих тестах.
  - [x] `get_activity_service`/`get_people_service`: проверка api/version (`driveactivity`/`v2`, `people`/`v1`), scope-строк (`drive.activity.readonly`, `directory.readonly`), `with_subject`, `FileNotFoundError` при отсутствии credentials.
  - [x] `resolve_domain`: матч по `legacyCommentId`; матч по `legacyDiscussionId`; пагинация (актор найден на второй странице); `personName → email → домен`; None-ветки (нет активности, нет `knownUser`, people без email).
- [x] Прогнать `pytest tests/test_drive_activity.py` — зелёное.

### Task 2: Конфиг — модель, лоадер, config.example.yml

**Files:**
- Modify: `src/drive_audit/model.py`
- Modify: `src/drive_audit/config_loader.py`
- Modify: `data/config.example.yml`
- Modify: `tests/test_moderate_delete.py` (или относящийся config-тест)

- [x] В `ModerateDeleteConfig` добавить `use_activity_api: bool = False` и `allowed_commenter_domains: List[str] = field(default_factory=list)`.
- [x] В `build_moderate_delete_config` читать `use_activity_api` (`bool(section.get(...))`) и `allowed_commenter_domains` (`list(section.get(...))`) с дефолтами из `ModerateDeleteConfig()`.
- [x] В `data/config.example.yml` (блок `commands.moderate_delete`) заменить закомментированные "reserved" строки на активные: `use_activity_api: false` и `allowed_commenter_domains: ["expertizeme.org"]` с комментарием о требуемой Cloud-настройке (включить Drive Activity API + People API, scopes `drive.activity.readonly`/`directory.readonly`, domain-wide delegation через `delegated_user`).
- [x] Тесты config builder: дефолты `use_activity_api=False`, `allowed_commenter_domains=[]`; переопределение из секции (`use_activity_api=True`, список доменов).
- [x] Прогнать `pytest` — зелёное.

### Task 3: Интеграция строгого фильтра в `scan` / `run_moderate_delete`

**Files:**
- Modify: `src/drive_audit/commands/moderate_delete.py`
- Modify: `tests/test_moderate_delete.py`

- [x] `scan(...)` — добавить параметр `domain_resolver=None`. После прохождения trigger и displayName-фильтра, если `md_config.use_activity_api and md_config.allowed_commenter_domains and domain_resolver is not None`:
  - [x] `domain = domain_resolver.resolve_domain(file_info.id, entry["comment_id"])`;
  - [x] набор `allowed_domains = {d.strip().lower() for d in md_config.allowed_commenter_domains if d and d.strip()}`;
  - [x] оставить кандидата только если `domain and domain.lower() in allowed_domains`; иначе `logger.info`/`debug` skip и `continue` (нерезолв `None` → skip).
- [x] `run_moderate_delete` (ветка `action == "scan"`): если `md_config.use_activity_api and md_config.allowed_commenter_domains` — построить `get_activity_service(drive_config)` + `get_people_service(drive_config)` и `CommenterDomainResolver(...)`, прокинуть в `scan(..., domain_resolver=resolver)`; иначе `domain_resolver=None` (строгий код не вызывается). Импортировать новые символы из `..drive_activity`.
- [x] Тесты в `tests/test_moderate_delete.py` (строить реальный `CommenterDomainResolver` поверх локальных fake Activity/People сервисов и передавать в `md.scan`):
  - [x] строгий режим: автор из `expertizeme.org` остаётся; чужой домен исключён; нерезолв (нет активности / нет `knownUser` / people без email) исключён — каждый с логом.
  - [x] default (`use_activity_api=False`): через `run_moderate_delete` с `get_activity_service`/`get_people_service`, замоканными на «бросить, если вызваны», убедиться что resolver не строится и поведение best-effort сохраняется (никаких Activity/People вызовов).
- [x] Прогнать `pytest tests/test_moderate_delete.py` — зелёное.

### Task 4: Verify acceptance criteria

- [x] Полный `pytest` — все тесты зелёные (существующие + новые). (189 passed)
- [x] `black src tests` — без изменений; `isort src tests` — без изменений. (65 files unchanged, isort clean)
- [x] Запустить `pytest --cov=src --cov-report=term`; убедиться, что новые ветки (`drive_activity.py`, строгий путь в `scan`) покрыты ≥80%. (drive_activity.py 100%, moderate_delete.py 95%)
- [x] Проверить приёмку: `use_activity_api: false` → ноль Activity/People вызовов, поведение как раньше; `use_activity_api: true` + `allowed_commenter_domains: ["expertizeme.org"]` → в Sheet только подтверждённые домены; существующие drive/spreadsheets scopes не изменены; новых зависимостей нет. (verified: isolated ACTIVITY/PEOPLE scopes, deps unchanged)

### Task 5: Update documentation (синк по AGENTS.md)

**Files:**
- Modify: `data/use-cases/moderate_delete.md` (RU)
- Modify: `skills/google-drive-access/references/moderate-delete.md` (EN)
- Modify: `skills/google-drive-access/SKILL.md`
- Modify: `README.md`

- [ ] RU (`data/use-cases/moderate_delete.md`) и EN (`skills/google-drive-access/references/moderate-delete.md`): описать строгий режим, флаг `use_activity_api`, `allowed_commenter_domains`, порядок фильтрации (trigger → displayName → домен); Cloud-настройка: включить Drive Activity API + People API, scopes `drive.activity.readonly` + `directory.readonly`, domain-wide delegation через `delegated_user`; отметить что внешние/нерезолвнутые авторы исключаются и что у Activity есть латенси.
- [ ] `skills/google-drive-access/SKILL.md` — обновить строку moderate_delete про строгий режим/флаг.
- [ ] `README.md` — раздел/строка про строгий доменный фильтр.
- [ ] Анонимизация: только плейсхолдеры (`<FILE_ID>`, `<DRIVE_ID>`, `user@example.com`), без реальных id/email/токенов.

## Post-Completion (manual / out-of-scope for task checkboxes)

- Реальная Cloud-настройка проекта (включение Activity/People API, выдача domain-wide delegation сервис-аккаунту) выполняется оператором вне кода — проверяется вручную в боевом окружении.
