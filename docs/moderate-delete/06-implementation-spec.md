# Спецификация реализации (v2) — решения зафиксированы

Назад к [обзору](README.md) · сводный [REPORT](REPORT.md) · возможность [05-comment-watch](05-comment-watch.md).

> Обновление **2026-06-15** по ответу заказчика. Это «что строим». Доки [01–04](README.md) — анализ вариантов (фон).

## Зафиксированные решения

| Развилка | Решение |
|----------|---------|
| Сигнал | **Комментарий `delete`** в документе (см. [05](05-comment-watch.md)) |
| Круг доверия | По умолчанию `*@expertizeme.org` (с оговоркой об идентичности — email из коммента недоступен) |
| Поверхность модерации | **Google Sheet** с колонкой подтверждения |
| Команды | **Две**: сбор → Sheet; применение из Sheet |
| Действие | **В корзину** (`trashed=true`), обратимо |
| Отчёт | по удалённому: всего + по каждому имя, путь, дата создания, дата изменения |

## Поток данных

```
[1] moderate_delete scan
      Comments API (+опц. Activity) → "delete"-комменты от круга
      → upsert строк в Google Sheet (вкладка pending), колонка approve пустая
[2] Человек: в Sheet ставит approve = yes
[3] moderate_delete apply
      читает Sheet → approve=yes → trash_file() → write-back статус
      → запись в отчёт удалённого + журнал
```

## Команды (CLI, по реестру `commands/__init__.py`)

- `moderate_delete scan [--dry-run]` — наполняет Sheet кандидатами. Идемпотентно (без дублей, пропуская уже-в-корзине и ранее отклонённые).
- `moderate_delete apply [--apply]` — удаляет одобренное; **dry-run по умолчанию**, реальное удаление по `--apply` (как в `delete_empty_folders`).
- (опц.) `moderate_delete report` — пересобрать отчёт по удалённому.

## Google Sheet — схема

Доступ: расшарить таблицу на email сервис-аккаунта (роль Editor). `sheet_id` — в конфиге. Библиотека: **gspread** (новая optional-зависимость; в репо её ещё нет — только `google-api-python-client`) либо raw Sheets API без новой зависимости. Рекомендуется gspread.

Вкладка `pending`:

| file_id | name | path | created | modified | size | commenter | comment | link | status | approve |
|---------|------|------|---------|----------|------|-----------|---------|------|--------|---------|

- `approve` — пусто; модератор ставит `yes`/`да`.
- `status` — `pending / trashed / rejected / error / no_access`.
- Идемпотентность: ключ `file_id` (+`comment_id`); не дублировать строки; пропускать `trashed`; не возвращать ранее отклонённые.

## Действие и права

- `trash_file(file_id)` — новый метод (`files.update(body={'trashed':True}, supportsAllDrives=True)`), см. [04](04-deletion-safety.md). Боту достаточно роли **Content manager** (см. [03](03-access-setup.md)).
- Защита: лимит `max_per_run`, по умолчанию папки пропускаем, `capabilities.canTrash` пред-проверкой, журнал.

## Отчёт по удалённому (требование заказчика)

- Куда: вкладка `deleted` в Sheet **и/или** CSV `data/deletions-report.csv` (по паттерну `export_csv.py`).
- Колонки: **`name`, `path`, `created`, `modified`** (+ служебные `file_id, deleted_at, approved_by, commenter`).
- **Итог:** всего удалено N (строка-итог / отдельная ячейка / лог).
- Источник дат: `createdTime`/`modifiedTime` из метаданных файла — забрать при `apply` **до** удаления.

## Конфиг (полный блок)

```yaml
commands:
  moderate_delete:
    sheet_id: "<GOOGLE_SHEET_ID>"
    comment_trigger: "(?i)^\\s*delete\\s*$"
    allowed_commenter_domains: ["expertizeme.org"]   # строгий (Activity+People)
    allowed_commenter_names: []                       # мягкий (displayName)
    scan_roots: []            # пусто = весь drive_id
    use_activity_api: false
    max_per_run: 200
    report_csv: "deletions-report.csv"
```

## Карта реализации (по чек-листу `AGENTS.md`)

- `drive_files.py`: `list_comments(file_id)`, `trash_file(file_id)` → facade в `google_client.py` + `__all__`.
- (опц.) `drive_activity.py` (Activity API) + People-resolve — для строгого домен-фильтра.
- `sheets_client.py` (gspread) — чтение/запись вкладок `pending`/`deleted`.
- `commands/moderate_delete.py` — `scan`/`apply`(/`report`) + `run_*`; регистрация в `commands/__init__.py` + argparse-сабпарсеры.
- `model.py` + `config_loader.py`: dataclass `ModerateDeleteConfig` + `build_moderate_delete_config` (по образцу `build_share_file_config`).
- Отчёт — по образцу `export_csv.save_files_csv` (UTF-8, `output_dir`).
- Док-синк: `data/use-cases/moderate_delete.md` (RU), `skills/google-drive-access/references/moderate_delete.md` (EN), строка в `SKILL.md`.
- Тесты: pytest + monkeypatch-фейки Comments/Sheets/Activity (как в `tests/test_commands.py`).

## Открытые вопросы (нужно твоё решение перед кодом)

1. **Идентичность/круг:** MVP — best-effort по `displayName` + человек-гейт, или сразу строгий домен через **Activity+People** (дороже)? (email из коммента недоступен — см. [05](05-comment-watch.md))
2. **Sheets:** добавляем `gspread` или raw Sheets API? `sheet_id` — существующая таблица или создать новую?
3. **Охват скана:** весь `drive_id`, заданные `scan_roots`, или инкрементально через Activity API?
4. **Триггер:** строго `delete` (равно/начинается), регистр? Реагировать на коммент верхнего уровня и/или на reply?
5. **Папки:** удалять по сигналу только файлы, или и папки (опасно — радиус поражения)?
