# Стадия 1 (v2) — Отслеживание комментариев в доках (переиспользуемая возможность)

Назад к [обзору](README.md) · сводный [REPORT](REPORT.md) · спецификация [06](06-implementation-spec.md).

Решено: **сигнал на удаление = комментарий `delete` в доке** (а не маркер в имени). Отслеживание комментариев делаем как **отдельную переиспользуемую возможность** — у неё будет несколько потребителей.

## Зачем (два потребителя)

1. **Сейчас:** сигнал на удаление — пользователь пишет комментарий `delete` в документе; бот находит такие комменты от заданного круга и кладёт в очередь на модерацию.
2. **На будущее:** мониторинг **новых комментариев в доках закрытых задач** — клиент пишет в документ, а там уже никто не смотрит. Та же машинерия (читать комменты + курсор «виденных») → уведомление ответственному (например, через telegram-assistant, см. [REPORT §6](REPORT.md)).

Поэтому проектируем не «поиск delete», а **comment-watch**: «прочитать комментарии набора файлов, найти новые/подходящие, отдать потребителю».

## Как Google отдаёт комментарии (факты, проверено)

- `comments.list` — **только по одному файлу** (обязателен `fileId`). **Глобального «списка всех комментов» нет.**
- Поля коммента: `content` (текст), `htmlContent`, `resolved`, `replies[]`, `createdTime`, `modifiedTime`, `deleted`, `quotedFileContent`, `anchor`, `author`.
- **`author` = только `displayName`** (+ `me`, `kind`, `photoLink`). Официально: *«The author's email address and permission ID will not be populated.»* → **email/домен автора из коммента недоступен.** [(reference)](https://developers.google.com/drive/api/reference/rest/v3/comments)
- Scope: хватает текущего полного `drive`. Комменты поддерживаются у Google Docs/Sheets/Slides и ряда бинарных типов.

## Как находить нужные комменты (две стратегии)

- **A. Полный обход.** Берём список файлов (скан уже есть) → `comments.list` на каждый → фильтр по триггеру. Просто, но дорого на большом диске (запрос на файл). Приемлемо для месячного ритма или ограниченного набора (`scan_roots`).
- **B. Инкрементально через Drive Activity API** (`drive.activity.readonly`). Спросить, у каких файлов недавно была активность-комментарий (курсор по времени), и звать `comments.list` только по ним. Бонус: Activity отдаёт актора как `people/XXX` → его email можно резолвить через **People API** (Directory). Минусы: доп. scope, Activity **не содержит текста** коммента (нужен всё равно Comments API), и нужно корректно сопоставить актора с конкретным комментом.

## Идентичность автора и круг доверия (главный нюанс)

Из Comments API доступен только **`displayName`** — строгий фильтр `*@expertizeme.org` напрямую невозможен. Варианты:

1. **Best-effort + человек-гейт (рекоменд. для MVP).** Берём все `delete`-комменты; в Google Sheet показываем `displayName` и текст; финальный гейт — модератор. Мягкий фильтр по `allowed_commenter_names` (список displayName) отсекает явный шум. Так как удаление и так модерируется, это безопасно.
2. **Строгий домен (апгрейд, Phase 2).** Drive Activity API → актор `people/XXX` → People API `people.get(personFields=emailAddresses)` → email → фильтр по `allowed_commenter_domains: [expertizeme.org]`. Точно, но дороже и со своей корреляцией.

## Состояние / курсор «виденных»

Чтобы отличать «новые» комменты и не дёргать повторно: хранить виденные `(file_id, comment_id, modifiedTime)` — по образцу идемпотентности из telegram-assistant (`OperationStore`/seen-index, см. [REPORT §2.2](REPORT.md)). Для будущего монитора закрытых задач — отмечать, по каким комментам уже уведомили.

## Конфиг (черновик)

```yaml
commands:
  moderate_delete:
    comment_trigger: "(?i)^\\s*delete\\s*$"          # что считаем сигналом
    allowed_commenter_domains: ["expertizeme.org"]   # строгий фильтр (нужен Activity+People)
    allowed_commenter_names: []                       # мягкий фильтр по displayName
    scan_roots: []          # ограничить набор папок (пусто = весь drive_id)
    use_activity_api: false  # включить инкрементальный режим (стратегия B)
```

## Что добавить в код (по паттерну репо, AGENTS.md)

- `drive_files.py`: `list_comments(file_id, fields=...)` (+ пагинация) → facade `list_comments(service, file_id)` в `google_client.py` и `__all__` — ровно как `list_files`/`delete_folder`.
- (опц., стратегия B) тонкий клиент Drive Activity + People-resolve.
- Курсор «виденных» — лёгкое хранилище (json/sqlite) рядом с `data/`.

Первый потребитель — команда удаления (см. [06](06-implementation-spec.md)). Второй — будущий монитор комментов закрытых задач (те же `list_comments` + курсор → уведомление через telegram-assistant).
