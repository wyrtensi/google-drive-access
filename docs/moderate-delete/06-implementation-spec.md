# Moderate Delete Filename Marker Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a moderated file deletion workflow where employees request deletion by appending `+delete` to any Drive file name, the system attributes the rename through Google Workspace Admin Reports, writes a queue to Google Sheets, and only trashes files approved in the Sheet.

**Architecture:** Add a `moderate_delete` CLI command with `scan`, `apply`, and `report` subcommands. Keep Drive scanning/trashing, Admin Reports rename attribution, and raw Sheets API access in separate modules so existing Drive audit commands keep their current Drive-only auth path. Use `files().update({"trashed": true})` for reversible deletion and never delete folders.

**Tech Stack:** Python 3.11+, `google-api-python-client`, Google Drive API v3, Google Sheets API v4, Google Workspace Admin Reports API, pytest fakes matching the existing test style.

---

## Final Decisions

- Signal: file name ends with `+delete`, default regex `(?i)\+delete\s*$`.
- Rationale: filename marker works for all Drive file types, including images, PDFs, archives, and other binaries where comments are awkward or unsupported.
- Trusted requester circle: actor email from Admin Reports must match configured domains, default `expertizeme.org`.
- Identity source: Google Workspace Admin Reports Drive audit event `rename`.
- Moderation surface: existing Google Sheet, configured by `sheet_id`, using raw Sheets API. Do not add `gspread`.
- Approval marker: moderator writes `1` in the `approve` column. Every other value is not approved.
- Delete action: move file to trash with Drive API `files.update(body={"trashed": true})`.
- Scope: scan files under the configured `drive.root_folder_id` inside `drive_id`.
- Files only: never trash folders. Shortcuts are skipped by default.
- Control row / global run switch: not included.
- Comment-based delete is not part of this feature. A future comment watcher for closed tasks should be a separate feature.

## Repository Findings

- CLI commands are registered in `src/drive_audit/commands/__init__.py`.
- Command modules live under `src/drive_audit/commands/` and expose `run_<command>(args, config_data, drive_config, service)`.
- Existing `get_service(config)` in `src/drive_audit/drive_client.py` builds only Drive API v3 with Drive scope and optional `google.delegated_user`. Keep this behavior for existing commands and the HTTP server.
- `DriveFiles.list_files()` already returns `id`, `name`, `mimeType`, `parents`, `createdTime`, `modifiedTime`, `trashed`, `size`, and shortcut details. That is enough to build paths and scan names.
- `scanner.build_file_tree()` respects `drive.root_folder_id`; this is correct for the employee workspace boundary.
- Existing mutating command `delete_empty_folders` performs live permanent deletion unless `--dry-run` is passed. Do not copy that execution contract. `moderate_delete apply` must be dry-run unless `--apply` is explicitly present.
- Existing permanent deletion uses `files().delete()`. Moderate delete needs a separate safe `trash_file()` wrapper using `files().update(body={"trashed": true})`.
- `export_csv.save_files_csv()` already demonstrates UTF-8 CSV output and date formatting.
- No code currently implements Sheets, Admin Reports, `trash_file`, or `moderate_delete`.
- Existing moderate-delete docs contain conflicting old decisions. They must be synchronized so filename marker `+delete` is the only current deletion signal.

## External API Facts

- Admin Reports Drive audit `rename` events expose the file id (`doc_id`), old name (`old_value`), new name (`new_value`), shared drive id (`shared_drive_id`), event time, and actor email on the activity record.
- Reports API data can lag. A scan should write `audit_missing` instead of guessing when a matching rename event is not available yet.
- Sheets API is already available through the existing `google-api-python-client` dependency.

Sources:
- Drive audit events: https://developers.google.com/workspace/admin/reports/v1/appendix/activity/drive
- Reports activities list: https://developers.google.com/workspace/admin/reports/reference/rest/v1/activities/list
- Sheets values API: https://developers.google.com/workspace/sheets/api/guides/values
- Drive files update: https://developers.google.com/workspace/drive/api/reference/rest/v3/files/update

## Workflow

1. Employee renames a file under the configured employee workspace folder:
   - `photo.jpg` -> `photo.jpg +delete`
   - `contract.pdf` -> `contract.pdf +delete`
2. `python -m drive_audit.commands --config data/config.yml moderate_delete scan` runs periodically or manually.
3. Scan lists non-trashed Drive files, builds paths with `root_folder_id`, and finds files whose current names end with `+delete`.
4. For each candidate, scan queries Admin Reports `rename` events for the same `doc_id` near the scan window.
5. A request is accepted only when Reports shows a rename where:
   - `old_value` did not end with `+delete`
   - `new_value` ends with `+delete`
   - actor email domain is allowed, default `expertizeme.org`
   - `shared_drive_id` is empty or equals the configured `drive_id`
6. Accepted requests are upserted into the `pending` Sheet with `status=pending` and `approve=0`.
7. Missing/ambiguous/outside-domain attribution is written visibly to the Sheet but is not eligible for apply.
8. Moderator reviews the Sheet and writes `1` in `approve` for rows that should be deleted.
9. `python -m drive_audit.commands --config data/config.yml moderate_delete apply --apply` reads approved rows, rechecks Drive state and the current `+delete` marker, then moves files to trash.
10. Apply updates the Sheet row, appends a row to `deleted`, writes or refreshes `deletions-report.csv`, and logs `Total deleted: N`.

## Config Shape

Add this block to `data/config.example.yml`:

```yaml
commands:
  moderate_delete:
    sheet_id: "<GOOGLE_SHEET_ID>"
    reports_delegated_user: "admin@example.com"
    allowed_requester_domains:
      - "expertizeme.org"
    marker_regex: "(?i)\\+delete\\s*$"
    audit_lookback_days: 30
    max_per_run: 200
    pending_sheet: "pending"
    deleted_sheet: "deleted"
    report_csv: "deletions-report.csv"
    report_summary: "deletions-report-summary.txt"
    allow_shortcuts: false
```

Rules:
- `reports_delegated_user` is required for `scan`. Do not silently reuse `google.delegated_user`.
- Drive keeps existing `google.delegated_user` behavior.
- Sheets uses service account credentials directly.
- `allowed_requester_domains` defaults to `["expertizeme.org"]`.
- `marker_regex` matches `+delete` at the end of the current file name, case-insensitive.

## Sheet Schemas

### `pending`

Columns:

```text
request_id
file_id
drive_id
name
path
mime_type
created
modified
size
requested_by
requested_domain
requested_at
old_name
new_name
audit_event_id
link
status
approve
deleted_at
error
```

Rules:
- `request_id = file_id + ":" + audit_event_id`.
- Upsert key is `request_id`.
- New accepted rows use `status=pending`, `approve=0`, empty `deleted_at`, empty `error`.
- `approve=1` is the only approval value.
- Scan does not overwrite a moderator's existing `approve=1`.
- Scan does not resurrect `trashed` or `rejected` rows for the same `request_id`.

### `deleted`

Columns:

```text
request_id
file_id
drive_id
name
path
created
modified
requested_by
requested_at
deleted_at
link
status
error
```

### Report Files

Detailed CSV path: `data/deletions-report.csv` by default.

Columns:

```text
file_id
name
path
created
modified
deleted_at
requested_by
requested_at
link
```

Summary path: `data/deletions-report-summary.txt` by default.

Content:

```text
Total deleted: N
```

The command logs `Total deleted this run: N`, writes one CSV row per deleted file, and refreshes the summary file with the cumulative total count from the `deleted` Sheet. This explicitly satisfies the report requirement: total count plus per-file name, path, created date, and modified date.

## Status Values

- `pending`: trusted `+delete` signal is ready for human approval.
- `trashed`: file was moved to trash.
- `rejected`: moderator marked the row as rejected manually.
- `error`: unexpected API or data error; keep the row visible.
- `no_access`: Drive metadata or trash call returned access denial.
- `not_found`: file no longer exists or is no longer visible.
- `already_trashed`: file was already in trash before apply.
- `marker_removed`: current file name no longer ends with `+delete`.
- `skipped_folder`: target is a folder; never trash it.
- `skipped_shortcut`: target is a shortcut and `allow_shortcuts=false`.
- `requester_not_allowed`: rename actor email is outside configured domains.
- `audit_missing`: no matching Admin Reports `rename` event was found.
- `identity_ambiguous`: multiple different actors could match the same file marker within the lookback window.

## Compatibility Guard

This feature adds APIs with new scopes. Existing commands must not start requiring those scopes.

- Keep `get_service(config)` behavior exactly as today: Drive API only, Drive scope only, `config.delegated_user` if present.
- Keep backward-compatible `SCOPES = DRIVE_SCOPES` alias in `drive_client.py`.
- Add separate builders for Sheets and Reports.
- Build Sheets and Reports services only inside `run_moderate_delete`, not in common CLI startup and not in the HTTP server.
- Existing commands must not require `sheet_id`, `reports_delegated_user`, Sheets API, Admin SDK API, or Reports scopes.
- Add tests that existing Drive service construction still only calls `build("drive", "v3", ...)`.

## File Map

- Modify `src/drive_audit/drive_client.py`: add scoped service builder, Sheets service builder, Reports service builder, keep `get_service` compatible.
- Modify `src/drive_audit/drive_files.py`: add `trash_file` and `get_trash_check_metadata`.
- Modify `src/drive_audit/google_client.py`: facade wrappers for `trash_file` and `get_trash_check_metadata`.
- Create `src/drive_audit/reports_client.py`: Admin Reports wrapper for Drive `rename` events and marker-addition attribution.
- Create `src/drive_audit/sheets_client.py`: raw Sheets API wrapper for headers, row reads, upserts, status updates, deleted rows, CSV report rows.
- Create `src/drive_audit/moderate_delete.py`: pure helpers and dataclasses for marker matching, queue rows, deleted rows, statuses, and report rows.
- Create `src/drive_audit/commands/moderate_delete.py`: CLI orchestration for `scan`, `apply`, and `report`.
- Modify `src/drive_audit/model.py`: add `ModerateDeleteConfig`.
- Modify `src/drive_audit/config_loader.py`: add `build_moderate_delete_config`.
- Modify `src/drive_audit/commands/__init__.py`: register nested `moderate_delete` command.
- Modify `data/config.example.yml`: add `commands.moderate_delete`.
- Modify `.gitignore`: keep `data/` ignored, but unignore `data/use-cases/` markdown runbooks if they are added.
- Modify docs:
  - `docs/TODO.md`
  - `docs/moderate-delete/README.md`
  - `docs/moderate-delete/01-marking.md`
  - `docs/moderate-delete/02-moderation.md`
  - `docs/moderate-delete/03-access-setup.md`
  - `docs/moderate-delete/04-deletion-safety.md`
  - `docs/moderate-delete/05-comment-watch.md`
  - `docs/moderate-delete/06-implementation-spec.md`
  - `docs/moderate-delete/REPORT.md`
  - `data/use-cases/moderate_delete.md`
  - `skills/google-drive-access/references/moderate_delete.md`
  - `skills/google-drive-access/SKILL.md`

---

## Task 1: Scoped Google Service Builders

**Files:**
- Modify: `src/drive_audit/drive_client.py`
- Test: `tests/test_drive_client_service.py`

- [ ] Add tests proving existing Drive service behavior remains unchanged and Reports requires explicit delegation.

```python
def test_get_service_keeps_drive_scope_and_delegated_user(monkeypatch, tmp_path):
    credentials_file = tmp_path / "service-account.json"
    credentials_file.write_text("{}", encoding="utf-8")
    seen = {}

    class FakeCreds:
        def with_subject(self, subject):
            seen["subject"] = subject
            return self

    def fake_from_file(path, scopes):
        seen["path"] = path
        seen["scopes"] = scopes
        return FakeCreds()

    def fake_build(api_name, api_version, credentials):
        seen["api"] = (api_name, api_version)
        return object()

    monkeypatch.setattr(
        "drive_audit.drive_client.service_account.Credentials.from_service_account_file",
        fake_from_file,
    )
    monkeypatch.setattr("drive_audit.drive_client.build", fake_build)

    config = make_drive_config(
        credentials_file=str(credentials_file),
        delegated_user="drive-user@example.com",
    )

    get_service(config)

    assert seen["api"] == ("drive", "v3")
    assert seen["scopes"] == ["https://www.googleapis.com/auth/drive"]
    assert seen["subject"] == "drive-user@example.com"


def test_get_reports_service_requires_explicit_delegated_user(tmp_path):
    credentials_file = tmp_path / "service-account.json"
    credentials_file.write_text("{}", encoding="utf-8")
    config = make_drive_config(credentials_file=str(credentials_file))

    with pytest.raises(ValueError, match="reports_delegated_user"):
        get_reports_service(config, "")
```

- [ ] Implement:

```python
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
REPORTS_SCOPES = ["https://www.googleapis.com/auth/admin.reports.audit.readonly"]

SCOPES = DRIVE_SCOPES


def get_api_service(
    config: DriveConfig,
    api_name: str,
    api_version: str,
    scopes: list[str],
    delegated_user: str | None = None,
):
    if not os.path.exists(config.credentials_file):
        raise FileNotFoundError(
            f"Credentials file not found: {config.credentials_file}"
        )
    creds = service_account.Credentials.from_service_account_file(
        config.credentials_file,
        scopes=scopes,
    )
    if delegated_user:
        creds = creds.with_subject(delegated_user)
    return build(api_name, api_version, credentials=creds)


def get_service(config: DriveConfig):
    return get_api_service(
        config,
        "drive",
        "v3",
        DRIVE_SCOPES,
        delegated_user=config.delegated_user,
    )


def get_sheets_service(config: DriveConfig):
    return get_api_service(config, "sheets", "v4", SHEETS_SCOPES)


def get_reports_service(config: DriveConfig, reports_delegated_user: str):
    if not reports_delegated_user:
        raise ValueError("reports_delegated_user is required for Admin Reports")
    return get_api_service(
        config,
        "admin",
        "reports_v1",
        REPORTS_SCOPES,
        delegated_user=reports_delegated_user,
    )
```

- [ ] Run:

```bash
python -m pytest tests/test_drive_client_service.py -v
```

## Task 2: Drive Trash Operations

**Files:**
- Modify: `src/drive_audit/drive_files.py`
- Modify: `src/drive_audit/google_client.py`
- Test: `tests/test_drive_files.py`
- Test: `tests/test_google_client.py`

- [ ] Add tests for trash metadata and trash update:

```python
def test_trash_file_sets_trashed_true():
    files_api = _FakeFilesListAndUpdate([])
    service = _FakeService(files_api)

    result = DriveFiles(service).trash_file("file-1", "drive-1")

    assert result["id"] == "file-1"
    assert files_api.update_calls == [
        {
            "fileId": "file-1",
            "supportsAllDrives": True,
            "body": {"trashed": True},
            "fields": TRASH_FIELDS,
        }
    ]


def test_get_trash_check_metadata_requests_safety_fields():
    files_api = _FakeFilesGet({"id": "file-1", "capabilities": {"canTrash": True}})
    service = _FakeService(files_api)

    result = DriveFiles(service).get_trash_check_metadata("file-1")

    assert result["id"] == "file-1"
    assert files_api.get_calls[0]["fields"] == TRASH_FIELDS
```

- [ ] Implement:

```python
TRASH_FIELDS = (
    "id,name,mimeType,parents,createdTime,modifiedTime,trashed,"
    "capabilities(canTrash),driveId,size,shortcutDetails"
)


def get_trash_check_metadata(self, file_id: str) -> Dict[str, Any]:
    return (
        self._service.files()
        .get(fileId=file_id, supportsAllDrives=True, fields=TRASH_FIELDS)
        .execute()
    )


def trash_file(self, file_id: str, drive_id: str = "") -> Dict[str, Any]:
    updated = (
        self._service.files()
        .update(
            fileId=file_id,
            supportsAllDrives=True,
            body={"trashed": True},
            fields=TRASH_FIELDS,
        )
        .execute()
    )
    for parent_id in updated.get("parents", []):
        self._cache.reset(parent_id, drive_id)
    return updated
```

- [ ] Add facade wrappers and `__all__` exports:

```python
def get_trash_check_metadata(service, file_id: str) -> Dict[str, Any]:
    facade = _with_facade(service)
    return facade.files.get_trash_check_metadata(file_id)


def trash_file(service, file_id: str, drive_id: str = "") -> Dict[str, Any]:
    facade = _with_facade(service)
    return facade.files.trash_file(file_id, drive_id)
```

- [ ] Run:

```bash
python -m pytest tests/test_drive_files.py tests/test_google_client.py -v
```

## Task 3: Admin Reports Rename Attribution

**Files:**
- Create: `src/drive_audit/reports_client.py`
- Test: `tests/test_reports_client.py`

- [ ] Add tests:

```python
def test_find_marker_addition_returns_trusted_rename():
    events = [
        make_rename_activity(
            file_id="file-1",
            drive_id="drive-1",
            actor_email="alice@expertizeme.org",
            old_name="photo.jpg",
            new_name="photo.jpg +delete",
            event_id="event-1",
        )
    ]

    result = find_marker_addition(events, r"(?i)\+delete\s*$", "drive-1")

    assert result.status == "matched"
    assert result.email == "alice@expertizeme.org"
    assert result.old_name == "photo.jpg"
    assert result.new_name == "photo.jpg +delete"


def test_find_marker_addition_ignores_rename_when_old_name_already_had_marker():
    events = [
        make_rename_activity(
            "file-1",
            "drive-1",
            "alice@expertizeme.org",
            "photo.jpg +delete",
            "photo FINAL.jpg +delete",
            "event-1",
        )
    ]

    result = find_marker_addition(events, r"(?i)\+delete\s*$", "drive-1")

    assert result.status == "missing"
```

- [ ] Implement:

```python
@dataclass(frozen=True)
class RenameMarkerMatch:
    status: str
    email: str
    event_id: str
    event_time: datetime | None
    old_name: str
    new_name: str


def parse_event_parameters(event: dict[str, Any]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for parameter in event.get("parameters", []):
        name = parameter.get("name")
        if not name:
            continue
        if "value" in parameter:
            parsed[name] = str(parameter["value"])
        elif "multiValue" in parameter:
            parsed[name] = ",".join(str(value) for value in parameter["multiValue"])
    return parsed


def find_marker_addition(
    activities: list[dict[str, Any]],
    marker_regex: str,
    drive_id: str,
) -> RenameMarkerMatch:
    matches: list[RenameMarkerMatch] = []
    for activity in activities:
        event_time = parse_report_time(activity["id"]["time"])
        event_id = activity.get("id", {}).get("uniqueQualifier", "")
        actor_email = activity.get("actor", {}).get("email", "").lower()
        for event in activity.get("events", []):
            if event.get("name") != "rename":
                continue
            params = parse_event_parameters(event)
            shared_drive_id = params.get("shared_drive_id", "")
            if shared_drive_id and shared_drive_id != drive_id:
                continue
            old_name = params.get("old_value", "")
            new_name = params.get("new_value", "")
            if name_has_marker(old_name, marker_regex):
                continue
            if not name_has_marker(new_name, marker_regex):
                continue
            matches.append(
                RenameMarkerMatch(
                    "matched",
                    actor_email,
                    event_id,
                    event_time,
                    old_name,
                    new_name,
                )
            )
    distinct_emails = sorted({match.email for match in matches if match.email})
    if not matches:
        return RenameMarkerMatch("missing", "", "", None, "", "")
    if len(distinct_emails) > 1:
        return RenameMarkerMatch("ambiguous", "", "", None, "", "")
    return sorted(matches, key=lambda match: match.event_time or datetime.min, reverse=True)[0]
```

- [ ] Implement Reports list:

```python
def list_rename_events(
    reports_service,
    file_id: str,
    start_time: datetime,
    end_time: datetime,
) -> list[dict[str, Any]]:
    activities: list[dict[str, Any]] = []
    page_token = None
    while True:
        response = (
            reports_service.activities()
            .list(
                userKey="all",
                applicationName="drive",
                eventName="rename",
                filters=f"doc_id=={file_id}",
                startTime=rfc3339(start_time),
                endTime=rfc3339(end_time),
                maxResults=1000,
                pageToken=page_token,
            )
            .execute()
        )
        activities.extend(response.get("items", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            return activities
```

- [ ] Run:

```bash
python -m pytest tests/test_reports_client.py -v
```

## Task 4: Raw Sheets Client

**Files:**
- Create: `src/drive_audit/sheets_client.py`
- Test: `tests/test_sheets_client.py`

- [ ] Add tests for row parsing and upsert:

```python
def test_row_to_dict_pads_missing_cells():
    assert row_to_dict(["request_id", "status", "approve"], ["file-1:e1", "pending"]) == {
        "request_id": "file-1:e1",
        "status": "pending",
        "approve": "",
    }


def test_upsert_updates_existing_row():
    service = FakeSheetsService(
        values={
            "pending!1:1": [["request_id", "status", "approve"]],
            "pending!A2:Z": [["file-1:e1", "pending", "0"]],
        }
    )
    table = SheetTable(service, "sheet-1", "pending", ["request_id", "status", "approve"])

    row_number = table.upsert_row(
        key_column="request_id",
        row={"request_id": "file-1:e1", "status": "pending", "approve": "1"},
    )

    assert row_number == 2
    assert service.update_calls[-1]["range"] == "pending!A2:C2"
```

- [ ] Implement `SheetTable` with exact row conversion and A1 range handling:

```python
from dataclasses import dataclass
from typing import Any


def row_to_dict(headers: list[str], row: list[str]) -> dict[str, str]:
    padded = list(row) + [""] * max(0, len(headers) - len(row))
    return dict(zip(headers, padded))


def dict_to_row(headers: list[str], values: dict[str, Any]) -> list[str]:
    return [str(values.get(header, "")) for header in headers]


def column_name(index: int) -> str:
    name = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        name = chr(ord("A") + remainder) + name
    return name


@dataclass
class SheetTable:
    service: Any
    spreadsheet_id: str
    title: str
    headers: list[str]

    def last_column(self) -> str:
        return column_name(len(self.headers))

    def ensure_headers(self) -> None:
        response = (
            self.service.spreadsheets()
            .values()
            .get(spreadsheetId=self.spreadsheet_id, range=f"{self.title}!1:1")
            .execute()
        )
        existing = response.get("values", [])
        if existing and existing[0] == self.headers:
            return
        self.service.spreadsheets().values().update(
            spreadsheetId=self.spreadsheet_id,
            range=f"{self.title}!A1:{self.last_column()}1",
            valueInputOption="RAW",
            body={"values": [self.headers]},
        ).execute()

    def read_rows(self, ensure_headers: bool = True) -> list[tuple[int, dict[str, str]]]:
        if ensure_headers:
            self.ensure_headers()
        response = (
            self.service.spreadsheets()
            .values()
            .get(
                spreadsheetId=self.spreadsheet_id,
                range=f"{self.title}!A2:{self.last_column()}",
            )
            .execute()
        )
        return [
            (index + 2, row_to_dict(self.headers, row))
            for index, row in enumerate(response.get("values", []))
        ]

    def append_row(self, row: dict[str, Any]) -> None:
        self.ensure_headers()
        self.service.spreadsheets().values().append(
            spreadsheetId=self.spreadsheet_id,
            range=f"{self.title}!A:{self.last_column()}",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": [dict_to_row(self.headers, row)]},
        ).execute()

    def update_row(self, row_number: int, row: dict[str, Any]) -> None:
        self.ensure_headers()
        self.service.spreadsheets().values().update(
            spreadsheetId=self.spreadsheet_id,
            range=f"{self.title}!A{row_number}:{self.last_column()}{row_number}",
            valueInputOption="RAW",
            body={"values": [dict_to_row(self.headers, row)]},
        ).execute()

    def upsert_row(self, key_column: str, row: dict[str, Any]) -> int:
        key_value = str(row[key_column])
        for row_number, existing in self.read_rows():
            if existing.get(key_column) == key_value:
                if existing.get("approve") == "1":
                    row["approve"] = "1"
                self.update_row(row_number, row)
                return row_number
        self.append_row(row)
        return len(self.read_rows()) + 1
```
- [ ] In scan dry-run, call `read_rows(ensure_headers=False)` so dry-run never mutates the Sheet.
- [ ] Run:

```bash
python -m pytest tests/test_sheets_client.py -v
```

## Task 5: Moderate Delete Config

**Files:**
- Modify: `src/drive_audit/model.py`
- Modify: `src/drive_audit/config_loader.py`
- Modify: `data/config.example.yml`
- Test: `tests/test_config_loader.py`

- [ ] Add dataclass:

```python
@dataclass
class ModerateDeleteConfig:
    sheet_id: str
    reports_delegated_user: str
    allowed_requester_domains: List[str] = field(default_factory=lambda: ["expertizeme.org"])
    marker_regex: str = r"(?i)\+delete\s*$"
    audit_lookback_days: int = 30
    max_per_run: int = 200
    pending_sheet: str = "pending"
    deleted_sheet: str = "deleted"
    report_csv: str = "deletions-report.csv"
    report_summary: str = "deletions-report-summary.txt"
    allow_shortcuts: bool = False
```

- [ ] Add builder reading from `config_data["commands"]["moderate_delete"]`:

```python
def build_moderate_delete_config(config_data: Dict[str, Any]) -> ModerateDeleteConfig:
    section = config_data.get("commands", {}).get("moderate_delete", {})
    return ModerateDeleteConfig(
        sheet_id=str(section.get("sheet_id", "")),
        reports_delegated_user=str(section.get("reports_delegated_user", "")),
        allowed_requester_domains=[
            str(domain).lower().lstrip("@")
            for domain in section.get("allowed_requester_domains", ["expertizeme.org"])
        ],
        marker_regex=str(section.get("marker_regex", r"(?i)\+delete\s*$")),
        audit_lookback_days=int(section.get("audit_lookback_days", 30)),
        max_per_run=int(section.get("max_per_run", 200)),
        pending_sheet=str(section.get("pending_sheet", "pending")),
        deleted_sheet=str(section.get("deleted_sheet", "deleted")),
        report_csv=str(section.get("report_csv", "deletions-report.csv")),
        report_summary=str(section.get("report_summary", "deletions-report-summary.txt")),
        allow_shortcuts=bool(section.get("allow_shortcuts", False)),
    )
```

- [ ] Add `commands.moderate_delete` block to `data/config.example.yml`.
- [ ] Run:

```bash
python -m pytest tests/test_config_loader.py -v
```

## Task 6: Moderate Delete Domain Logic

**Files:**
- Create: `src/drive_audit/moderate_delete.py`
- Test: `tests/test_moderate_delete.py`

- [ ] Implement constants, headers, and helpers:

```python
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
SHORTCUT_MIME_TYPE = "application/vnd.google-apps.shortcut"

PENDING_HEADERS = [
    "request_id",
    "file_id",
    "drive_id",
    "name",
    "path",
    "mime_type",
    "created",
    "modified",
    "size",
    "requested_by",
    "requested_domain",
    "requested_at",
    "old_name",
    "new_name",
    "audit_event_id",
    "link",
    "status",
    "approve",
    "deleted_at",
    "error",
]

DELETED_HEADERS = [
    "request_id",
    "file_id",
    "drive_id",
    "name",
    "path",
    "created",
    "modified",
    "requested_by",
    "requested_at",
    "deleted_at",
    "link",
    "status",
    "error",
]

REPORT_HEADERS = [
    "file_id",
    "name",
    "path",
    "created",
    "modified",
    "deleted_at",
    "requested_by",
    "requested_at",
    "link",
]


@dataclass(frozen=True)
class ApplyResult:
    planned_count: int
    trashed_count: int
    rows: list[dict[str, str]]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def drive_file_link(file_id: str) -> str:
    return f"https://drive.google.com/file/d/{file_id}/view"


def name_has_marker(name: str, marker_regex: str) -> bool:
    return re.search(marker_regex, name or "") is not None


def actor_domain_allowed(email: str, allowed_domains: list[str]) -> bool:
    if "@" not in email:
        return False
    return email.rsplit("@", 1)[1].lower() in {
        domain.lower().lstrip("@") for domain in allowed_domains
    }


def is_approved(row: dict[str, str]) -> bool:
    return row.get("approve", "").strip() == "1"


def should_skip_file(file_info, allow_shortcuts: bool) -> str:
    if file_info.mime_type == FOLDER_MIME_TYPE:
        return "skipped_folder"
    if file_info.mime_type == SHORTCUT_MIME_TYPE and not allow_shortcuts:
        return "skipped_shortcut"
    return ""
```

- [ ] Add these row-builder functions exactly:

```python
def requested_domain(email: str) -> str:
    return email.rsplit("@", 1)[1].lower() if "@" in email else ""


def build_pending_row(
    file_info,
    match,
    drive_id: str,
    status: str,
    approve: str = "0",
    error: str = "",
) -> dict[str, str]:
    request_id = f"{file_info.id}:{match.event_id or 'missing'}"
    requested_at = rfc3339(match.event_time) if match.event_time else ""
    return {
        "request_id": request_id,
        "file_id": file_info.id,
        "drive_id": drive_id,
        "name": file_info.name,
        "path": file_info.location,
        "mime_type": file_info.mime_type,
        "created": rfc3339(file_info.created),
        "modified": rfc3339(file_info.modified),
        "size": "" if file_info.size_bytes is None else str(file_info.size_bytes),
        "requested_by": match.email,
        "requested_domain": requested_domain(match.email),
        "requested_at": requested_at,
        "old_name": match.old_name,
        "new_name": match.new_name,
        "audit_event_id": match.event_id,
        "link": drive_file_link(file_info.id),
        "status": status,
        "approve": approve,
        "deleted_at": "",
        "error": error,
    }


def build_deleted_row(
    pending_row: dict[str, str],
    trashed_metadata: dict[str, Any],
    drive_id: str,
) -> dict[str, str]:
    return {
        "request_id": pending_row.get("request_id", ""),
        "file_id": pending_row.get("file_id", ""),
        "drive_id": drive_id,
        "name": trashed_metadata.get("name") or pending_row.get("name", ""),
        "path": pending_row.get("path", ""),
        "created": pending_row.get("created", ""),
        "modified": pending_row.get("modified", ""),
        "requested_by": pending_row.get("requested_by", ""),
        "requested_at": pending_row.get("requested_at", ""),
        "deleted_at": pending_row.get("deleted_at", ""),
        "link": pending_row.get("link", ""),
        "status": pending_row.get("status", ""),
        "error": pending_row.get("error", ""),
    }
```
- [ ] Add tests:

```python
def test_name_has_marker_accepts_plus_delete_at_end():
    assert name_has_marker("photo.jpg +delete", r"(?i)\+delete\s*$")
    assert name_has_marker("photo.jpg+Delete", r"(?i)\+delete\s*$")
    assert not name_has_marker("photo.jpg delete", r"(?i)\+delete\s*$")
    assert not name_has_marker("photo +delete copy.jpg", r"(?i)\+delete\s*$")


def test_is_approved_accepts_only_one():
    assert is_approved({"approve": "1"})
    assert not is_approved({"approve": "yes"})
    assert not is_approved({"approve": "0"})
```

- [ ] Run:

```bash
python -m pytest tests/test_moderate_delete.py -v
```

## Task 7: Scan Orchestration

**Files:**
- Create: `src/drive_audit/commands/moderate_delete.py`
- Test: `tests/test_moderate_delete_command.py`

- [ ] Implement scan:

```python
def scan_moderate_delete(
    drive_service,
    sheets_service,
    reports_service,
    drive_config,
    moderate_config,
    dry_run: bool = False,
) -> list[dict[str, str]]:
    raw_files = list(list_files(drive_service, drive_config.drive_id, limit=drive_config.limit))
    processed_files = build_file_tree(raw_files, drive_config)
    pending_table = SheetTable(
        sheets_service,
        moderate_config.sheet_id,
        moderate_config.pending_sheet,
        PENDING_HEADERS,
    )
    existing_rows = {
        row["request_id"]: row
        for _, row in pending_table.read_rows(ensure_headers=not dry_run)
    }
    start_time = utc_now() - timedelta(days=moderate_config.audit_lookback_days)
    end_time = utc_now()
    rows_to_write: list[dict[str, str]] = []

    for file_info in processed_files:
        skip_status = should_skip_file(file_info, moderate_config.allow_shortcuts)
        if skip_status:
            continue
        if not name_has_marker(file_info.name, moderate_config.marker_regex):
            continue
        activities = list_rename_events(
            reports_service,
            file_info.id,
            start_time,
            end_time,
        )
        match = find_marker_addition(
            activities,
            moderate_config.marker_regex,
            drive_config.drive_id,
        )
        row = build_scan_row(file_info, match, drive_config, moderate_config, existing_rows)
        rows_to_write.append(row)
        if not dry_run:
            pending_table.upsert_row("request_id", row)

    return rows_to_write
```

- [ ] Add `build_scan_row` next to `scan_moderate_delete`:

```python
def build_scan_row(
    file_info,
    match,
    drive_config,
    moderate_config,
    existing_rows: dict[str, dict[str, str]],
) -> dict[str, str]:
    if match.status == "missing":
        status = "audit_missing"
        error = "No matching rename event found in Admin Reports"
    elif match.status == "ambiguous":
        status = "identity_ambiguous"
        error = "Multiple rename actors matched this marker"
    elif not actor_domain_allowed(match.email, moderate_config.allowed_requester_domains):
        status = "requester_not_allowed"
        error = f"Requester {match.email} is outside allowed domains"
    else:
        status = "pending"
        error = ""

    request_id = f"{file_info.id}:{match.event_id or 'missing'}"
    existing = existing_rows.get(request_id, {})
    approve = existing.get("approve", "0")
    if existing.get("status") in {"trashed", "rejected"}:
        status = existing["status"]
        error = existing.get("error", "")

    return build_pending_row(
        file_info=file_info,
        match=match,
        drive_id=drive_config.drive_id,
        status=status,
        approve=approve,
        error=error,
    )
```

- [ ] Tests:
  - writes pending for `photo.jpg +delete` with trusted rename actor
  - ignores file outside `root_folder_id`
  - writes `audit_missing` when no rename event matches
  - writes `requester_not_allowed` for outside-domain actor
  - dry-run does not mutate Sheet

- [ ] Run:

```bash
python -m pytest tests/test_moderate_delete_command.py -v
```

## Task 8: Apply and Report Orchestration

**Files:**
- Modify: `src/drive_audit/commands/moderate_delete.py`
- Modify: `src/drive_audit/moderate_delete.py`
- Test: `tests/test_moderate_delete_command.py`

- [ ] Implement apply:

```python
def apply_moderate_delete(
    drive_service,
    sheets_service,
    drive_config,
    moderate_config,
    apply: bool = False,
) -> ApplyResult:
    pending_table = SheetTable(
        sheets_service,
        moderate_config.sheet_id,
        moderate_config.pending_sheet,
        PENDING_HEADERS,
    )
    deleted_table = SheetTable(
        sheets_service,
        moderate_config.sheet_id,
        moderate_config.deleted_sheet,
        DELETED_HEADERS,
    )
    approved = [
        (row_number, row)
        for row_number, row in pending_table.read_rows()
        if row.get("status") == "pending" and is_approved(row)
    ][: moderate_config.max_per_run]

    trashed_rows: list[dict[str, str]] = []
    for row_number, row in approved:
        status, error = validate_apply_row(drive_service, row, moderate_config)
        if status:
            row["status"] = status
            row["error"] = error
            pending_table.update_row(row_number, row)
            continue
        if not apply:
            continue
        try:
            trashed = trash_file(drive_service, row["file_id"], drive_config.drive_id)
        except HttpError as error:
            row["status"] = "no_access" if getattr(error.resp, "status", None) == 403 else "error"
            row["error"] = str(error)
            pending_table.update_row(row_number, row)
            continue
        row["status"] = "trashed"
        row["deleted_at"] = rfc3339(utc_now())
        row["error"] = ""
        pending_table.update_row(row_number, row)
        deleted_row = build_deleted_row(row, trashed, drive_config.drive_id)
        deleted_table.append_row(deleted_row)
        trashed_rows.append(deleted_row)

    if apply:
        write_deletions_report(drive_config, moderate_config, deleted_table)
    return ApplyResult(
        planned_count=len(approved),
        trashed_count=len(trashed_rows),
        rows=trashed_rows,
    )
```

- [ ] Add `validate_apply_row` in `src/drive_audit/commands/moderate_delete.py`:

```python
def validate_apply_row(
    drive_service,
    row: dict[str, str],
    moderate_config,
) -> tuple[str, str]:
    try:
        metadata = get_trash_check_metadata(drive_service, row["file_id"])
    except HttpError as error:
        status_code = getattr(error.resp, "status", None)
        if status_code == 404:
            return "not_found", str(error)
        if status_code == 403:
            return "no_access", str(error)
        return "error", str(error)

    if metadata.get("trashed"):
        return "already_trashed", ""
    if metadata.get("mimeType") == FOLDER_MIME_TYPE:
        return "skipped_folder", ""
    if metadata.get("mimeType") == SHORTCUT_MIME_TYPE and not moderate_config.allow_shortcuts:
        return "skipped_shortcut", ""
    if metadata.get("capabilities", {}).get("canTrash") is False:
        return "no_access", "capabilities.canTrash is false"
    if not name_has_marker(metadata.get("name", ""), moderate_config.marker_regex):
        return "marker_removed", ""
    return "", ""
```

- [ ] Add `write_deletions_report` in `src/drive_audit/commands/moderate_delete.py`:

```python
def write_deletions_report(
    drive_config,
    moderate_config,
    deleted_table: SheetTable,
) -> int:
    import csv
    import os

    rows = [row for _, row in deleted_table.read_rows()]
    os.makedirs(drive_config.output_dir, exist_ok=True)

    csv_path = os.path.join(drive_config.output_dir, moderate_config.report_csv)
    with open(csv_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=REPORT_HEADERS)
        writer.writeheader()
        for row in rows:
            writer.writerow({header: row.get(header, "") for header in REPORT_HEADERS})

    summary_path = os.path.join(drive_config.output_dir, moderate_config.report_summary)
    with open(summary_path, "w", encoding="utf-8") as handle:
        handle.write(f"Total deleted: {len(rows)}\n")

    return len(rows)
```

- [ ] Add `refresh_moderate_delete_report` in `src/drive_audit/commands/moderate_delete.py`:

```python
def refresh_moderate_delete_report(
    sheets_service,
    drive_config,
    moderate_config,
) -> int:
    deleted_table = SheetTable(
        sheets_service,
        moderate_config.sheet_id,
        moderate_config.deleted_sheet,
        DELETED_HEADERS,
    )
    return write_deletions_report(drive_config, moderate_config, deleted_table)
```
- [ ] Tests:
  - dry-run does not trash
  - apply trashes only `status=pending` and `approve=1`
  - apply skips when marker was removed
  - apply skips folders
  - report CSV contains name, path, created, modified
  - report summary contains total deleted count

- [ ] Run:

```bash
python -m pytest tests/test_moderate_delete_command.py tests/test_moderate_delete.py -v
```

## Task 9: CLI Registration

**Files:**
- Modify: `src/drive_audit/commands/__init__.py`
- Test: `tests/test_moderate_delete_command.py`

- [ ] Register `moderate_delete` in `COMMAND_REGISTRY` and `COMMAND_LOG_FILES`.
- [ ] Add nested parser:

```python
moderate_parser = subparsers.add_parser(
    "moderate_delete",
    help="Moderate file deletion requests made through +delete filename markers",
)
moderate_subparsers = moderate_parser.add_subparsers(
    dest="moderate_delete_action",
    required=True,
)
scan_parser = moderate_subparsers.add_parser("scan", help="Scan +delete markers into Sheet")
scan_parser.add_argument("--dry-run", action="store_true", help="Show Sheet rows without writing")
apply_parser = moderate_subparsers.add_parser("apply", help="Trash approved Sheet rows")
apply_parser.add_argument("--apply", action="store_true", help="Actually move approved files to trash")
moderate_subparsers.add_parser("report", help="Refresh deletion report CSV")
```

- [ ] Add `run_moderate_delete` in `src/drive_audit/commands/moderate_delete.py`. It must create only the services needed by the selected action:

```python
from loguru import logger


def run_moderate_delete(args, config_data, drive_config, drive_service) -> None:
    moderate_config = build_moderate_delete_config(config_data)
    sheets_service = get_sheets_service(drive_config)

    if args.moderate_delete_action == "scan":
        reports_service = get_reports_service(
            drive_config,
            moderate_config.reports_delegated_user,
        )
        rows = scan_moderate_delete(
            drive_service,
            reports_service,
            sheets_service,
            drive_config,
            moderate_config,
            dry_run=args.dry_run,
        )
        action = "would write" if args.dry_run else "wrote"
        logger.info("Scan {} {} queue row(s)", action, len(rows))
        return

    if args.moderate_delete_action == "apply":
        result = apply_moderate_delete(
            drive_service,
            sheets_service,
            drive_config,
            moderate_config,
            apply=args.apply,
        )
        if args.apply:
            logger.info("Total deleted this run: {}", result.trashed_count)
        else:
            logger.info(
                "[dry-run] Would trash {} approved pending file(s)",
                result.planned_count,
            )
        return

    if args.moderate_delete_action == "report":
        count = refresh_moderate_delete_report(
            sheets_service,
            drive_config,
            moderate_config,
        )
        logger.info("Report refreshed with {} cumulative deleted file row(s)", count)
        return

    raise ValueError(f"Unknown moderate_delete action: {args.moderate_delete_action}")
```
- [ ] Run:

```bash
python -m pytest tests/test_moderate_delete_command.py -v
```

## Task 10: Documentation Sync and Old Tail Removal

**Files:**
- Modify: `.gitignore`
- Modify: `docs/TODO.md`
- Modify: `docs/moderate-delete/README.md`
- Modify: `docs/moderate-delete/01-marking.md`
- Modify: `docs/moderate-delete/02-moderation.md`
- Modify: `docs/moderate-delete/03-access-setup.md`
- Modify: `docs/moderate-delete/04-deletion-safety.md`
- Modify: `docs/moderate-delete/05-comment-watch.md`
- Modify: `docs/moderate-delete/06-implementation-spec.md`
- Modify: `docs/moderate-delete/REPORT.md`
- Create: `data/use-cases/moderate_delete.md`
- Create: `skills/google-drive-access/references/moderate_delete.md`
- Modify: `skills/google-drive-access/SKILL.md`

- [ ] Rewrite `06-implementation-spec.md` to final decisions:
  - signal is filename suffix `+delete`
  - actor email comes from Admin Reports `rename`
  - default allowed domain is `expertizeme.org`
  - Sheets uses raw Sheets API
  - approval is `approve=1`
  - apply moves files to trash
  - report contains total plus name, path, created, modified per file
  - folders are never deleted
  - comments are not deletion signal

- [ ] Update `05-comment-watch.md`:
  - keep comment watching only as future separate capability for closed-task comment monitoring
  - state that moderate delete no longer uses comments

- [ ] Update `01-marking.md`:
  - make `+delete` filename suffix the final chosen signal
  - explain why: works for all file types, including images
  - keep comment discussion only as historical background

- [ ] Update `02-moderation.md`:
  - Google Sheet is the final moderation surface
  - approval marker is `approve=1`
  - remove CSV-first and `gspread` recommendations from final workflow

- [ ] Update `03-access-setup.md` and `04-deletion-safety.md`:
  - current signal is filename suffix `+delete`
  - requester identity comes from Admin Reports rename actor
  - trash safety stays unchanged

- [ ] Update `.gitignore` so committed runbooks under `data/use-cases/` are not ignored:

```gitignore
data/
!data/config.example.yml
!data/use-cases/
!data/use-cases/*.md
```

- [ ] Add runbook `data/use-cases/moderate_delete.md` in Russian.
- [ ] Add English skill reference mirroring the runbook without real ids or tokens.
- [ ] Search docs for stale current-workflow references:

```bash
rg -n "comment signal|create_comment|gspread|approve=yes|approve = yes|delete this file|Activity\\+People|lastModifyingUser" docs data/use-cases skills/google-drive-access
```

Expected:
- Matches under historical/background sections are allowed only when explicitly labeled historical.
- No final workflow section tells the user to use comments for deletion.
- No final workflow section recommends `gspread`.

## Task 11: Full Verification

- [ ] Install test dependencies:

```bash
python -m pip install -e .[test]
```

- [ ] Run focused tests:

```bash
python -m pytest \
  tests/test_drive_client_service.py \
  tests/test_drive_files.py \
  tests/test_google_client.py \
  tests/test_reports_client.py \
  tests/test_sheets_client.py \
  tests/test_moderate_delete.py \
  tests/test_moderate_delete_command.py \
  tests/test_config_loader.py \
  -v
```

- [ ] Run full suite:

```bash
python -m pytest --cov=src --cov-report=term --cov-report=xml
```

- [ ] Format:

```bash
python -m black src tests
python -m isort src tests
```

- [ ] Run full suite again.

- [ ] Run stale-tail check:

```bash
rg -n "comment signal|create_comment|delete this file|gspread|approve=yes|Activity\\+People" src tests docs/moderate-delete data/config.example.yml
```

Expected:
- No matches in `src` or tests.
- Docs matches are historical only, not current workflow.

## Manual Google Workspace Smoke Test

1. Configure:
   - service account has Drive access to the Shared Drive/folder
   - service account has Editor access to the Sheet
   - Domain-Wide Delegation includes Reports scope
   - `reports_delegated_user` is an admin allowed to read Drive audit events
2. Create `Moderate Delete Smoke.txt` under `root_folder_id`.
3. As `alice@expertizeme.org`, rename it to `Moderate Delete Smoke.txt +delete`.
4. Run:

```bash
python -m drive_audit.commands --config data/config.yml moderate_delete scan --dry-run
```

Expected:
- Logs show one would-be pending row.
- `requested_by` is `alice@expertizeme.org`.
- No Sheet writes occur.

5. Run:

```bash
python -m drive_audit.commands --config data/config.yml moderate_delete scan
```

Expected:
- `pending` tab has one row with `status=pending`, `approve=0`.

6. Set `approve=1` in the Sheet.
7. Run:

```bash
python -m drive_audit.commands --config data/config.yml moderate_delete apply
```

Expected:
- Dry-run logs the approved file but does not trash it.

8. Run:

```bash
python -m drive_audit.commands --config data/config.yml moderate_delete apply --apply
```

Expected:
- File is in Drive trash.
- `pending.status=trashed`.
- `deleted` tab has one row.
- `data/deletions-report.csv` exists.
- Logs include `Total deleted: 1`.

9. Rename a test file to `External Actor.txt +delete` as `client@example.com`.
10. Run scan.

Expected:
- Row status is `requester_not_allowed`.
- Apply ignores the row even if `approve=1`.

11. Remove `+delete` from an approved file before apply.
12. Run apply.

Expected:
- File is not trashed.
- Row status becomes `marker_removed`.

## Non-Goals

- Do not delete permanently.
- Do not trash folders.
- Do not use comments as the deletion signal.
- Do not infer identity from `lastModifyingUser`.
- Do not add `gspread`.
- Do not add a global control row.
- Do not include Telegram, Planfix, or a web UI in this feature.

## Risks and Mitigations

- **Reports delay:** Admin audit events may lag. Write `audit_missing`; later scans can update the same file when Reports catches up.
- **Multiple renames:** Use the latest valid rename where old name did not have marker and new name has marker.
- **External users adding marker:** Admin Reports actor email is checked against `allowed_requester_domains`; outside-domain rows get `requester_not_allowed`.
- **Marker removed before approval:** Apply re-reads metadata and skips with `marker_removed`.
- **Concurrent apply runs:** No distributed lock in this feature. Drive trash is idempotent enough for manual operations, and Sheet status updates expose final state.
- **False positives:** `+delete` is more explicit than plain `delete`; human approval in Sheet is still required.

## Self-Review

- Spec coverage: filename `+delete` signal, trusted `expertizeme.org` circle, Sheet moderation, separate apply command, deletion report, files-only deletion, raw Sheets API, and configured-root scan are covered.
- Placeholder scan: no open placeholder markers remain.
- Type consistency: config names, sheet headers, status names, and command names are consistent across tasks.
- Compatibility check: existing Drive-only commands keep the old `get_service` path and do not require Sheets or Reports.
- Old-tail check: implementation tasks contain no comment-based deletion path, no `gspread`, and no `lastModifyingUser` identity path.
