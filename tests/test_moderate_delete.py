"""Tests for the moderate_delete Sheets client and command."""

import json
import re
from pathlib import Path

import pytest

from drive_audit.model import DriveConfig
from drive_audit.sheets_client import (
    DELETED_HEADERS,
    DELETED_TAB,
    PENDING_HEADERS,
    PENDING_TAB,
    SheetsClient,
    get_sheets_service,
)

# ---------------------------------------------------------------------------
# In-memory fake Sheets v4 service
# ---------------------------------------------------------------------------


def _parse_a1(cell: str):
    """Parse an A1 cell reference (e.g. ``K2``) into (col_index, row_index), 0-based."""
    match = re.match(r"^([A-Z]+)(\d+)$", cell)
    assert match, f"unsupported cell ref: {cell}"
    letters, number = match.group(1), int(match.group(2))
    col = 0
    for char in letters:
        col = col * 26 + (ord(char) - ord("A") + 1)
    return col - 1, number - 1


class _Executable:
    def __init__(self, result):
        self._result = result

    def execute(self):
        return self._result


class FakeValues:
    def __init__(self, store):
        self._store = store

    def get(self, spreadsheetId, range):
        tab = range.split("!")[0]
        return _Executable({"values": [list(r) for r in self._store.get(tab, [])]})

    def update(self, spreadsheetId, range, valueInputOption, body):
        tab, _, cell = range.partition("!")
        start_col, start_row = _parse_a1(cell) if cell else (0, 0)
        grid = self._store.setdefault(tab, [])
        for r_off, row_values in enumerate(body["values"]):
            row_idx = start_row + r_off
            while len(grid) <= row_idx:
                grid.append([])
            row = grid[row_idx]
            for c_off, value in enumerate(row_values):
                col_idx = start_col + c_off
                while len(row) <= col_idx:
                    row.append("")
                row[col_idx] = value
        return _Executable({"updatedRange": range})

    def append(self, spreadsheetId, range, valueInputOption, insertDataOption, body):
        tab = range.split("!")[0]
        grid = self._store.setdefault(tab, [])
        for row_values in body["values"]:
            grid.append(list(row_values))
        return _Executable({"updates": {"updatedRows": len(body["values"])}})


class FakeSpreadsheets:
    def __init__(self, store):
        self._store = store
        self._values = FakeValues(store)

    def values(self):
        return self._values

    def get(self, spreadsheetId):
        sheets = [
            {"properties": {"title": title}} for title in sorted(self._store.keys())
        ]
        return _Executable({"sheets": sheets})

    def batchUpdate(self, spreadsheetId, body):
        for request in body["requests"]:
            add = request.get("addSheet")
            if add:
                title = add["properties"]["title"]
                self._store.setdefault(title, [])
        return _Executable({"replies": []})


class FakeSheetsService:
    def __init__(self, store=None):
        self.store = {} if store is None else store
        self._spreadsheets = FakeSpreadsheets(self.store)

    def spreadsheets(self):
        return self._spreadsheets


def _client(store=None):
    service = FakeSheetsService(store)
    return SheetsClient(service, "sheet123"), service


# ---------------------------------------------------------------------------
# get_sheets_service
# ---------------------------------------------------------------------------


class DummyCreds:
    last_path = None
    last_scopes = None

    @classmethod
    def from_service_account_file(cls, path, scopes):
        cls.last_path = path
        cls.last_scopes = scopes
        return cls()

    def with_subject(self, subject):
        self.subject = subject
        return self


def _drive_config(tmp_path: Path, delegated_user=None):
    credentials_file = tmp_path / "creds.json"
    credentials_file.write_text(json.dumps({"type": "service_account"}))
    return DriveConfig(
        credentials_file=str(credentials_file),
        delegated_user=delegated_user,
        drive_id="drive123",
        root_folder_id="root123",
        root_folder_name="Root",
        include_trashed=False,
        include_shortcuts=True,
        max_depth=None,
        limit=None,
        public_subdir=None,
        output_dir="./data",
        yaml_file="drive_audit.yml",
        files_csv="files.csv",
        permissions_csv="permissions.csv",
        list_folder_children_cache_timeout=3600,
    )


def test_get_sheets_service_uses_spreadsheets_scope_and_subject(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "drive_audit.sheets_client.service_account.Credentials", DummyCreds
    )
    built = {}

    def fake_build(api, version, credentials):
        built["api"] = api
        built["version"] = version
        built["credentials"] = credentials
        return "sheets-service"

    monkeypatch.setattr("drive_audit.sheets_client.build", fake_build)

    config = _drive_config(tmp_path, delegated_user="delegate@example.com")
    service = get_sheets_service(config)

    assert service == "sheets-service"
    assert built["api"] == "sheets"
    assert built["version"] == "v4"
    assert "spreadsheets" in DummyCreds.last_scopes[0]
    assert getattr(built["credentials"], "subject", None) == "delegate@example.com"


def test_get_sheets_service_missing_credentials(tmp_path):
    config = _drive_config(tmp_path)
    config.credentials_file = str(tmp_path / "missing.json")
    with pytest.raises(FileNotFoundError):
        get_sheets_service(config)


# ---------------------------------------------------------------------------
# ensure_tabs
# ---------------------------------------------------------------------------


def test_ensure_tabs_creates_both_with_headers():
    client, service = _client()
    client.ensure_tabs()

    assert service.store[PENDING_TAB][0] == PENDING_HEADERS
    assert service.store[DELETED_TAB][0] == DELETED_HEADERS


def test_ensure_tabs_is_idempotent_and_preserves_data():
    client, service = _client()
    client.ensure_tabs()
    service.store[PENDING_TAB].append(["f1", "c1"])
    client.ensure_tabs()

    # No duplicate header rows, existing data untouched.
    assert service.store[PENDING_TAB][0] == PENDING_HEADERS
    assert service.store[PENDING_TAB][1] == ["f1", "c1"]


# ---------------------------------------------------------------------------
# read_pending / upsert_pending
# ---------------------------------------------------------------------------


def _pending_row(file_id, comment_id, status="pending", approve=""):
    return {
        "file_id": file_id,
        "comment_id": comment_id,
        "name": f"name-{file_id}",
        "path": f"/path/{file_id}",
        "created": "2026-01-01",
        "modified": "2026-02-01",
        "size": "10",
        "commenter": "Alice",
        "comment": "delete",
        "link": f"https://drive/{file_id}",
        "status": status,
        "approve": approve,
    }


def test_read_pending_maps_headers_to_values():
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending([_pending_row("f1", "c1", approve="yes")])

    rows = client.read_pending()
    assert len(rows) == 1
    assert rows[0]["file_id"] == "f1"
    assert rows[0]["comment_id"] == "c1"
    assert rows[0]["approve"] == "yes"
    assert rows[0]["commenter"] == "Alice"


def test_upsert_pending_skips_duplicate_keys():
    client, _ = _client()
    client.ensure_tabs()

    appended = client.upsert_pending([_pending_row("f1", "c1")])
    assert appended == 1

    # Same key again -> nothing added (idempotent).
    appended = client.upsert_pending([_pending_row("f1", "c1")])
    assert appended == 0
    assert len(client.read_pending()) == 1


def test_upsert_pending_skips_terminal_status_rows():
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending([_pending_row("f1", "c1", status="trashed")])
    client.upsert_pending([_pending_row("f2", "c2", status="rejected")])

    # Re-scan surfaces same candidates -> must not resurrect handled rows.
    added = client.upsert_pending(
        [_pending_row("f1", "c1"), _pending_row("f2", "c2"), _pending_row("f3", "c3")]
    )
    assert added == 1
    keys = {(r["file_id"], r["comment_id"]) for r in client.read_pending()}
    assert keys == {("f1", "c1"), ("f2", "c2"), ("f3", "c3")}


def test_upsert_pending_distinguishes_comment_id():
    client, _ = _client()
    client.ensure_tabs()
    added = client.upsert_pending([_pending_row("f1", "c1"), _pending_row("f1", "c2")])
    assert added == 2
    assert len(client.read_pending()) == 2


# ---------------------------------------------------------------------------
# update_status
# ---------------------------------------------------------------------------


def test_update_status_writes_back():
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending([_pending_row("f1", "c1"), _pending_row("f2", "c2")])

    assert client.update_status("f2", "c2", "trashed") is True

    rows = {(r["file_id"], r["comment_id"]): r for r in client.read_pending()}
    assert rows[("f2", "c2")]["status"] == "trashed"
    assert rows[("f1", "c1")]["status"] == "pending"


def test_update_status_missing_row_returns_false():
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending([_pending_row("f1", "c1")])
    assert client.update_status("nope", "nope", "trashed") is False


def test_update_status_empty_sheet_returns_false():
    # pending tab never created -> no values at all.
    client, _ = _client()
    assert client.update_status("f1", "c1", "trashed") is False


def test_update_status_missing_header_returns_false():
    # Header row lacks the required ``status`` column.
    store = {PENDING_TAB: [["file_id", "comment_id"], ["f1", "c1"]]}
    client, _ = _client(store)
    assert client.update_status("f1", "c1", "trashed") is False


# ---------------------------------------------------------------------------
# append_deleted / read_deleted
# ---------------------------------------------------------------------------


def test_append_deleted_records_rows():
    client, _ = _client()
    client.ensure_tabs()
    rows = [
        {
            "file_id": "f1",
            "name": "doc",
            "path": "/path",
            "created": "2026-01-01",
            "modified": "2026-02-01",
            "deleted_at": "2026-06-21",
            "approved_by": "yes",
            "commenter": "Alice",
        }
    ]
    assert client.append_deleted(rows, total=1) == 1

    stored = client.read_deleted()
    assert len(stored) == 1
    assert stored[0]["file_id"] == "f1"
    assert stored[0]["deleted_at"] == "2026-06-21"


def test_append_deleted_empty_is_noop():
    client, _ = _client()
    client.ensure_tabs()
    assert client.append_deleted([], total=0) == 0
    assert client.read_deleted() == []


# ---------------------------------------------------------------------------
# scan command
# ---------------------------------------------------------------------------

from types import SimpleNamespace

from drive_audit.commands import moderate_delete as md
from drive_audit.model import ModerateDeleteConfig

ROOT_ID = "root123"


def _raw_file(file_id, name, parents, mime="application/vnd.google-apps.document"):
    return {
        "id": file_id,
        "name": name,
        "mimeType": mime,
        "parents": parents,
        "createdTime": "2026-01-01T00:00:00.000Z",
        "modifiedTime": "2026-02-01T00:00:00.000Z",
        "size": "100",
    }


def _raw_folder(file_id, name, parents):
    folder = _raw_file(
        file_id, name, parents, mime="application/vnd.google-apps.folder"
    )
    folder.pop("size", None)
    return folder


def _comment(comment_id, content, author):
    return {
        "comment_id": comment_id,
        "content": content,
        "author_display_name": author,
        "created_time": "2026-03-01T00:00:00.000Z",
    }


def _install_drive_fakes(monkeypatch, raw_files, comments_by_id):
    monkeypatch.setattr(
        md, "list_files", lambda service, drive_id, limit=None: list(raw_files)
    )
    monkeypatch.setattr(
        md,
        "list_comments",
        lambda service, file_id: list(comments_by_id.get(file_id, [])),
    )


def test_scan_matches_trigger_and_filters_names(monkeypatch, tmp_path):
    raw_files = [
        _raw_file("f1", "doc1", [ROOT_ID]),
        _raw_file("f2", "doc2", [ROOT_ID]),
    ]
    comments = {
        "f1": [
            _comment("c-alice", "delete", "Alice"),
            _comment("c-bob", "Delete", "Bob"),
        ],
        "f2": [_comment("c-x", "please delete this file", "Alice")],
    }
    _install_drive_fakes(monkeypatch, raw_files, comments)

    client, _ = _client()
    config = _drive_config(tmp_path)
    md_config = ModerateDeleteConfig(
        sheet_id="sheet123", allowed_commenter_names=["Alice"]
    )

    candidates = md.scan(None, client, config, md_config)

    # Only Alice's exact "delete" on f1 survives the name filter and the trigger.
    assert len(candidates) == 1
    assert candidates[0]["file_id"] == "f1"
    assert candidates[0]["comment_id"] == "c-alice"
    assert candidates[0]["status"] == "pending"
    assert candidates[0]["approve"] == ""

    rows = client.read_pending()
    assert {(r["file_id"], r["comment_id"]) for r in rows} == {("f1", "c-alice")}


def test_scan_trigger_handles_case_and_whitespace(monkeypatch, tmp_path):
    raw_files = [_raw_file("f1", "doc1", [ROOT_ID])]
    comments = {"f1": [_comment("c1", "  DELETE  ", "Carol")]}
    _install_drive_fakes(monkeypatch, raw_files, comments)

    client, _ = _client()
    md_config = ModerateDeleteConfig(sheet_id="sheet123")
    candidates = md.scan(None, client, _drive_config(tmp_path), md_config)

    assert len(candidates) == 1
    assert candidates[0]["commenter"] == "Carol"


def test_scan_skips_folders(monkeypatch, tmp_path):
    raw_files = [_raw_folder("folder1", "Bin", [ROOT_ID])]
    comments = {"folder1": [_comment("c1", "delete", "Alice")]}
    _install_drive_fakes(monkeypatch, raw_files, comments)

    client, _ = _client()
    md_config = ModerateDeleteConfig(sheet_id="sheet123")
    candidates = md.scan(None, client, _drive_config(tmp_path), md_config)

    assert candidates == []
    assert client.read_pending() == []


def test_scan_dry_run_does_not_write(monkeypatch, tmp_path):
    raw_files = [_raw_file("f1", "doc1", [ROOT_ID])]
    comments = {"f1": [_comment("c1", "delete", "Alice")]}
    _install_drive_fakes(monkeypatch, raw_files, comments)

    client, service = _client()
    md_config = ModerateDeleteConfig(sheet_id="sheet123")
    candidates = md.scan(None, client, _drive_config(tmp_path), md_config, dry_run=True)

    assert len(candidates) == 1
    # Nothing was persisted to the sheet.
    assert service.store == {}


def test_scan_is_idempotent(monkeypatch, tmp_path):
    raw_files = [_raw_file("f1", "doc1", [ROOT_ID])]
    comments = {"f1": [_comment("c1", "delete", "Alice")]}
    _install_drive_fakes(monkeypatch, raw_files, comments)

    client, _ = _client()
    config = _drive_config(tmp_path)
    md_config = ModerateDeleteConfig(sheet_id="sheet123")

    md.scan(None, client, config, md_config)
    md.scan(None, client, config, md_config)

    rows = client.read_pending()
    assert len(rows) == 1


def test_scan_respects_scan_roots(monkeypatch, tmp_path):
    raw_files = [
        _raw_folder("folderA", "A", [ROOT_ID]),
        _raw_file("in_a", "doc_in_a", ["folderA"]),
        _raw_file("out", "doc_out", [ROOT_ID]),
    ]
    comments = {
        "in_a": [_comment("c1", "delete", "Alice")],
        "out": [_comment("c2", "delete", "Alice")],
    }
    _install_drive_fakes(monkeypatch, raw_files, comments)

    client, _ = _client()
    md_config = ModerateDeleteConfig(sheet_id="sheet123", scan_roots=["folderA"])
    candidates = md.scan(None, client, _drive_config(tmp_path), md_config)

    assert {c["file_id"] for c in candidates} == {"in_a"}


def test_run_moderate_delete_dispatches_scan(monkeypatch, tmp_path):
    raw_files = [_raw_file("f1", "doc1", [ROOT_ID])]
    comments = {"f1": [_comment("c1", "delete", "Alice")]}
    _install_drive_fakes(monkeypatch, raw_files, comments)

    service = FakeSheetsService()
    monkeypatch.setattr(md, "get_sheets_service", lambda drive_config: service)

    config_data = {"commands": {"moderate_delete": {"sheet_id": "sheet123"}}}
    args = SimpleNamespace(action="scan", dry_run=False)

    md.run_moderate_delete(args, config_data, _drive_config(tmp_path), None)

    assert any(
        row[:2] == ["f1", "c1"] for row in service.store.get(PENDING_TAB, [])[1:]
    )


def test_run_moderate_delete_requires_sheet_id(tmp_path):
    config_data = {"commands": {"moderate_delete": {}}}
    args = SimpleNamespace(action="scan", dry_run=False)
    with pytest.raises(ValueError):
        md.run_moderate_delete(args, config_data, _drive_config(tmp_path), None)


# ---------------------------------------------------------------------------
# scan: strict commenter-domain filter (use_activity_api)
# ---------------------------------------------------------------------------

from drive_audit.drive_activity import CommenterDomainResolver
from tests.test_drive_activity import (
    FakeActivityService,
    FakePeopleService,
    _comment_activity,
)


def _strict_resolver(pages_by_item, emails_by_person):
    return CommenterDomainResolver(
        FakeActivityService(pages_by_item), FakePeopleService(emails_by_person)
    )


def test_scan_strict_domain_keeps_trusted_author(monkeypatch, tmp_path):
    raw_files = [_raw_file("f1", "doc1", [ROOT_ID])]
    comments = {"f1": [_comment("c1", "delete", "Alice")]}
    _install_drive_fakes(monkeypatch, raw_files, comments)

    resolver = _strict_resolver(
        {"items/f1": [{"activities": [_comment_activity("c1", "people/p1")]}]},
        {"people/p1": "alice@expertizeme.org"},
    )

    client, _ = _client()
    md_config = ModerateDeleteConfig(
        sheet_id="sheet123",
        use_activity_api=True,
        allowed_commenter_domains=["ExpertizeMe.org"],
    )
    candidates = md.scan(
        None, client, _drive_config(tmp_path), md_config, domain_resolver=resolver
    )

    assert {c["file_id"] for c in candidates} == {"f1"}


def test_scan_strict_domain_excludes_foreign_domain(monkeypatch, tmp_path):
    raw_files = [_raw_file("f1", "doc1", [ROOT_ID])]
    comments = {"f1": [_comment("c1", "delete", "Mallory")]}
    _install_drive_fakes(monkeypatch, raw_files, comments)

    resolver = _strict_resolver(
        {"items/f1": [{"activities": [_comment_activity("c1", "people/p1")]}]},
        {"people/p1": "mallory@evil.com"},
    )

    client, _ = _client()
    md_config = ModerateDeleteConfig(
        sheet_id="sheet123",
        use_activity_api=True,
        allowed_commenter_domains=["expertizeme.org"],
    )
    candidates = md.scan(
        None, client, _drive_config(tmp_path), md_config, domain_resolver=resolver
    )

    assert candidates == []
    assert client.read_pending() == []


def test_scan_strict_domain_excludes_unresolved_author(monkeypatch, tmp_path):
    raw_files = [_raw_file("f1", "doc1", [ROOT_ID])]
    comments = {"f1": [_comment("c1", "delete", "Ghost")]}
    _install_drive_fakes(monkeypatch, raw_files, comments)

    # No activity for the file -> resolve_domain returns None -> strict reject.
    resolver = _strict_resolver({"items/f1": []}, {})

    client, _ = _client()
    md_config = ModerateDeleteConfig(
        sheet_id="sheet123",
        use_activity_api=True,
        allowed_commenter_domains=["expertizeme.org"],
    )
    candidates = md.scan(
        None, client, _drive_config(tmp_path), md_config, domain_resolver=resolver
    )

    assert candidates == []


def test_scan_strict_domain_excludes_person_without_email(monkeypatch, tmp_path):
    raw_files = [_raw_file("f1", "doc1", [ROOT_ID])]
    comments = {"f1": [_comment("c1", "delete", "Alice")]}
    _install_drive_fakes(monkeypatch, raw_files, comments)

    # Activity resolves to a person, but People returns no email -> reject.
    resolver = _strict_resolver(
        {"items/f1": [{"activities": [_comment_activity("c1", "people/p1")]}]},
        {},
    )

    client, _ = _client()
    md_config = ModerateDeleteConfig(
        sheet_id="sheet123",
        use_activity_api=True,
        allowed_commenter_domains=["expertizeme.org"],
    )
    candidates = md.scan(
        None, client, _drive_config(tmp_path), md_config, domain_resolver=resolver
    )

    assert candidates == []


def test_scan_strict_domain_not_applied_without_resolver(monkeypatch, tmp_path):
    raw_files = [_raw_file("f1", "doc1", [ROOT_ID])]
    comments = {"f1": [_comment("c1", "delete", "Alice")]}
    _install_drive_fakes(monkeypatch, raw_files, comments)

    client, _ = _client()
    # use_activity_api set but no resolver passed -> best-effort, no domain gate.
    md_config = ModerateDeleteConfig(
        sheet_id="sheet123",
        use_activity_api=True,
        allowed_commenter_domains=["expertizeme.org"],
    )
    candidates = md.scan(None, client, _drive_config(tmp_path), md_config)

    assert {c["file_id"] for c in candidates} == {"f1"}


def test_run_moderate_delete_strict_mode_builds_resolver(monkeypatch, tmp_path):
    raw_files = [
        _raw_file("f1", "doc1", [ROOT_ID]),
        _raw_file("f2", "doc2", [ROOT_ID]),
    ]
    comments = {
        "f1": [_comment("c1", "delete", "Alice")],
        "f2": [_comment("c2", "delete", "Mallory")],
    }
    _install_drive_fakes(monkeypatch, raw_files, comments)

    service = FakeSheetsService()
    monkeypatch.setattr(md, "get_sheets_service", lambda drive_config: service)
    monkeypatch.setattr(
        md,
        "get_activity_service",
        lambda drive_config: FakeActivityService(
            {
                "items/f1": [{"activities": [_comment_activity("c1", "people/p1")]}],
                "items/f2": [{"activities": [_comment_activity("c2", "people/p2")]}],
            }
        ),
    )
    monkeypatch.setattr(
        md,
        "get_people_service",
        lambda drive_config: FakePeopleService(
            {
                "people/p1": "alice@expertizeme.org",
                "people/p2": "mallory@evil.com",
            }
        ),
    )

    config_data = {
        "commands": {
            "moderate_delete": {
                "sheet_id": "sheet123",
                "use_activity_api": True,
                "allowed_commenter_domains": ["expertizeme.org"],
            }
        }
    }
    args = SimpleNamespace(action="scan", dry_run=False)

    md.run_moderate_delete(args, config_data, _drive_config(tmp_path), None)

    keys = {tuple(row[:2]) for row in service.store.get(PENDING_TAB, [])[1:]}
    assert keys == {("f1", "c1")}


def test_run_moderate_delete_default_skips_activity_services(monkeypatch, tmp_path):
    raw_files = [_raw_file("f1", "doc1", [ROOT_ID])]
    comments = {"f1": [_comment("c1", "delete", "Alice")]}
    _install_drive_fakes(monkeypatch, raw_files, comments)

    service = FakeSheetsService()
    monkeypatch.setattr(md, "get_sheets_service", lambda drive_config: service)

    def _boom(drive_config):
        raise AssertionError("activity/people services must not be built by default")

    monkeypatch.setattr(md, "get_activity_service", _boom)
    monkeypatch.setattr(md, "get_people_service", _boom)

    # Default config: use_activity_api unset -> no resolver, best-effort behaviour.
    config_data = {"commands": {"moderate_delete": {"sheet_id": "sheet123"}}}
    args = SimpleNamespace(action="scan", dry_run=False)

    md.run_moderate_delete(args, config_data, _drive_config(tmp_path), None)

    assert any(
        row[:2] == ["f1", "c1"] for row in service.store.get(PENDING_TAB, [])[1:]
    )


# ---------------------------------------------------------------------------
# apply / report commands
# ---------------------------------------------------------------------------

FIXED_NOW = "2026-06-21T12:00:00+00:00"


def _meta(
    name="doc",
    mime="application/vnd.google-apps.document",
    can_trash=True,
    created="2026-05-01T00:00:00.000Z",
    modified="2026-05-02T00:00:00.000Z",
):
    return {
        "id": "x",
        "name": name,
        "mimeType": mime,
        "createdTime": created,
        "modifiedTime": modified,
        "capabilities": {"canTrash": can_trash},
    }


def _install_apply_fakes(monkeypatch, meta_by_id):
    trashed = []
    monkeypatch.setattr(
        md, "get_file_metadata", lambda service, file_id: dict(meta_by_id[file_id])
    )
    monkeypatch.setattr(
        md, "trash_file", lambda service, file_id: trashed.append(file_id)
    )
    monkeypatch.setattr(md, "_utcnow_iso", lambda: FIXED_NOW)
    return trashed


def _apply_config(tmp_path):
    config = _drive_config(tmp_path)
    config.output_dir = str(tmp_path)
    return config


def _read_csv(path: Path):
    import csv as _csv

    with path.open(encoding="utf-8") as handle:
        return list(_csv.DictReader(handle))


def test_apply_only_trashes_approved_yes_and_da(monkeypatch, tmp_path):
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending(
        [
            _pending_row("f1", "c1", approve="yes"),
            _pending_row("f2", "c2", approve=""),
            _pending_row("f3", "c3", approve="no"),
            _pending_row("f4", "c4", approve="ДА"),
        ]
    )
    trashed = _install_apply_fakes(monkeypatch, {f"f{i}": _meta() for i in range(1, 5)})
    md_config = ModerateDeleteConfig(sheet_id="sheet123", report_csv="report.csv")

    deleted = md.apply(None, client, _apply_config(tmp_path), md_config, apply=True)

    assert sorted(trashed) == ["f1", "f4"]
    assert {r["file_id"] for r in deleted} == {"f1", "f4"}


def test_apply_dry_run_does_not_trash_or_write(monkeypatch, tmp_path):
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending([_pending_row("f1", "c1", approve="yes")])
    trashed = _install_apply_fakes(monkeypatch, {"f1": _meta()})
    md_config = ModerateDeleteConfig(sheet_id="sheet123", report_csv="report.csv")

    deleted = md.apply(None, client, _apply_config(tmp_path), md_config, apply=False)

    assert trashed == []
    assert len(deleted) == 1  # would-be deletion still reported
    rows = {(r["file_id"], r["comment_id"]): r for r in client.read_pending()}
    assert rows[("f1", "c1")]["status"] == "pending"
    assert client.read_deleted() == []
    assert not (tmp_path / "report.csv").exists()


def test_apply_respects_max_per_run(monkeypatch, tmp_path):
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending(
        [_pending_row(f"f{i}", f"c{i}", approve="yes") for i in range(5)]
    )
    trashed = _install_apply_fakes(monkeypatch, {f"f{i}": _meta() for i in range(5)})
    md_config = ModerateDeleteConfig(
        sheet_id="sheet123", max_per_run=2, report_csv="report.csv"
    )

    deleted = md.apply(None, client, _apply_config(tmp_path), md_config, apply=True)

    assert len(trashed) == 2
    assert len(deleted) == 2


def test_apply_skips_folders_and_no_trash_capability(monkeypatch, tmp_path):
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending(
        [
            _pending_row("folder", "c1", approve="yes"),
            _pending_row("locked", "c2", approve="yes"),
            _pending_row("ok", "c3", approve="yes"),
        ]
    )
    trashed = _install_apply_fakes(
        monkeypatch,
        {
            "folder": _meta(mime="application/vnd.google-apps.folder"),
            "locked": _meta(can_trash=False),
            "ok": _meta(),
        },
    )
    md_config = ModerateDeleteConfig(sheet_id="sheet123", report_csv="report.csv")

    md.apply(None, client, _apply_config(tmp_path), md_config, apply=True)

    assert trashed == ["ok"]
    statuses = {
        (r["file_id"], r["comment_id"]): r["status"] for r in client.read_pending()
    }
    assert statuses[("folder", "c1")] == "no_access"
    assert statuses[("locked", "c2")] == "no_access"
    assert statuses[("ok", "c3")] == "trashed"


def test_apply_records_dates_from_metadata_before_deletion(monkeypatch, tmp_path):
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending([_pending_row("f1", "c1", approve="yes")])
    _install_apply_fakes(
        monkeypatch,
        {
            "f1": _meta(
                name="Live Name",
                created="2099-01-01T00:00:00.000Z",
                modified="2099-02-02T00:00:00.000Z",
            )
        },
    )
    md_config = ModerateDeleteConfig(sheet_id="sheet123", report_csv="report.csv")

    deleted = md.apply(None, client, _apply_config(tmp_path), md_config, apply=True)

    record = deleted[0]
    assert record["name"] == "Live Name"
    assert record["created"] == "2099-01-01T00:00:00.000Z"
    assert record["modified"] == "2099-02-02T00:00:00.000Z"
    assert record["deleted_at"] == FIXED_NOW
    assert record["approved_by"] == "yes"
    assert record["commenter"] == "Alice"


def test_apply_writes_report_csv_and_deleted_tab(monkeypatch, tmp_path):
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending(
        [
            _pending_row("f1", "c1", approve="yes"),
            _pending_row("f2", "c2", approve="да"),
        ]
    )
    _install_apply_fakes(monkeypatch, {"f1": _meta(name="a"), "f2": _meta(name="b")})
    md_config = ModerateDeleteConfig(sheet_id="sheet123", report_csv="report.csv")

    md.apply(None, client, _apply_config(tmp_path), md_config, apply=True)

    deleted = client.read_deleted()
    assert {r["file_id"] for r in deleted} == {"f1", "f2"}

    csv_path = tmp_path / "report.csv"
    assert csv_path.exists()
    reader = _read_csv(csv_path)
    assert {r["file_id"] for r in reader} == {"f1", "f2"}
    assert reader[0]["commenter"] == "Alice"
    assert reader[0]["deleted_at"] == FIXED_NOW


def test_apply_records_deletion_even_if_status_writeback_fails(monkeypatch, tmp_path):
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending([_pending_row("f1", "c1", approve="yes")])
    _install_apply_fakes(monkeypatch, {"f1": _meta(name="a")})
    md_config = ModerateDeleteConfig(sheet_id="sheet123", report_csv="report.csv")

    # The file is already trashed; a transient Sheets failure on the status
    # write-back must not lose the deletion from the audit trail.
    def boom(file_id, comment_id, status):
        raise RuntimeError("sheets boom")

    monkeypatch.setattr(client, "update_status", boom)

    deleted = md.apply(None, client, _apply_config(tmp_path), md_config, apply=True)

    assert {r["file_id"] for r in deleted} == {"f1"}
    assert {r["file_id"] for r in client.read_deleted()} == {"f1"}


def test_report_rebuilds_csv_from_deleted(tmp_path):
    client, _ = _client()
    client.ensure_tabs()
    client.append_deleted(
        [
            {
                "file_id": "f9",
                "name": "old",
                "path": "/p",
                "created": "2026-01-01",
                "modified": "2026-02-01",
                "deleted_at": "2026-06-01",
                "approved_by": "yes",
                "commenter": "Bob",
            }
        ],
        total=1,
    )
    md_config = ModerateDeleteConfig(sheet_id="sheet123", report_csv="rebuilt.csv")

    rows = md.report(client, _apply_config(tmp_path), md_config)

    assert len(rows) == 1
    csv_path = tmp_path / "rebuilt.csv"
    assert csv_path.exists()
    reader = _read_csv(csv_path)
    assert reader[0]["file_id"] == "f9"
    assert reader[0]["commenter"] == "Bob"


def test_run_moderate_delete_dispatches_apply(monkeypatch, tmp_path):
    service = FakeSheetsService()
    monkeypatch.setattr(md, "get_sheets_service", lambda drive_config: service)
    captured = {}

    def fake_apply(service_arg, sheets_client, drive_config, md_config, apply=False):
        captured["apply"] = apply
        return []

    monkeypatch.setattr(md, "apply", fake_apply)
    config_data = {"commands": {"moderate_delete": {"sheet_id": "sheet123"}}}
    args = SimpleNamespace(action="apply", apply=True)

    md.run_moderate_delete(args, config_data, _drive_config(tmp_path), None)

    assert captured["apply"] is True


def test_run_moderate_delete_rejects_unknown_action(monkeypatch, tmp_path):
    service = FakeSheetsService()
    monkeypatch.setattr(md, "get_sheets_service", lambda drive_config: service)
    config_data = {"commands": {"moderate_delete": {"sheet_id": "sheet123"}}}
    args = SimpleNamespace(action="bogus")

    with pytest.raises(ValueError, match="Unsupported moderate_delete action"):
        md.run_moderate_delete(args, config_data, _drive_config(tmp_path), None)


def test_run_moderate_delete_dispatches_report(monkeypatch, tmp_path):
    service = FakeSheetsService()
    monkeypatch.setattr(md, "get_sheets_service", lambda drive_config: service)
    called = {}
    monkeypatch.setattr(
        md, "report", lambda *args, **kwargs: called.setdefault("ran", True)
    )
    config_data = {"commands": {"moderate_delete": {"sheet_id": "sheet123"}}}
    args = SimpleNamespace(action="report")

    md.run_moderate_delete(args, config_data, _drive_config(tmp_path), None)

    assert called.get("ran") is True


# ---------------------------------------------------------------------------
# apply: error paths, non-pending skip, ensure_tabs wiring (audit-trail safety)
# ---------------------------------------------------------------------------


def test_apply_marks_error_when_metadata_read_fails(monkeypatch, tmp_path):
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending([_pending_row("f1", "c1", approve="yes")])

    def boom(service, file_id):
        raise RuntimeError("metadata boom")

    monkeypatch.setattr(md, "get_file_metadata", boom)
    monkeypatch.setattr(md, "_utcnow_iso", lambda: FIXED_NOW)
    md_config = ModerateDeleteConfig(sheet_id="sheet123", report_csv="report.csv")

    deleted = md.apply(None, client, _apply_config(tmp_path), md_config, apply=True)

    assert deleted == []
    statuses = {r["file_id"]: r["status"] for r in client.read_pending()}
    assert statuses["f1"] == "error"


def test_apply_marks_error_when_trash_fails(monkeypatch, tmp_path):
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending([_pending_row("f1", "c1", approve="yes")])
    monkeypatch.setattr(md, "get_file_metadata", lambda service, file_id: _meta())

    def boom(service, file_id):
        raise RuntimeError("trash boom")

    monkeypatch.setattr(md, "trash_file", boom)
    monkeypatch.setattr(md, "_utcnow_iso", lambda: FIXED_NOW)
    md_config = ModerateDeleteConfig(sheet_id="sheet123", report_csv="report.csv")

    deleted = md.apply(None, client, _apply_config(tmp_path), md_config, apply=True)

    assert deleted == []
    statuses = {r["file_id"]: r["status"] for r in client.read_pending()}
    assert statuses["f1"] == "error"
    assert client.read_deleted() == []


def test_apply_continues_past_failing_file(monkeypatch, tmp_path):
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending(
        [
            _pending_row("bad", "c1", approve="yes"),
            _pending_row("ok", "c2", approve="yes"),
        ]
    )

    def meta(service, file_id):
        if file_id == "bad":
            raise RuntimeError("boom")
        return _meta()

    trashed = []
    monkeypatch.setattr(md, "get_file_metadata", meta)
    monkeypatch.setattr(
        md, "trash_file", lambda service, file_id: trashed.append(file_id)
    )
    monkeypatch.setattr(md, "_utcnow_iso", lambda: FIXED_NOW)
    md_config = ModerateDeleteConfig(sheet_id="sheet123", report_csv="report.csv")

    md.apply(None, client, _apply_config(tmp_path), md_config, apply=True)

    assert trashed == ["ok"]
    statuses = {r["file_id"]: r["status"] for r in client.read_pending()}
    assert statuses["bad"] == "error"
    assert statuses["ok"] == "trashed"


def test_apply_skips_non_pending_even_if_approved(monkeypatch, tmp_path):
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending(
        [
            _pending_row("done", "c1", status="trashed", approve="yes"),
            _pending_row("rej", "c2", status="rejected", approve="yes"),
        ]
    )
    trashed = _install_apply_fakes(monkeypatch, {"done": _meta(), "rej": _meta()})
    md_config = ModerateDeleteConfig(sheet_id="sheet123", report_csv="report.csv")

    deleted = md.apply(None, client, _apply_config(tmp_path), md_config, apply=True)

    assert trashed == []
    assert deleted == []


def test_apply_skips_when_capabilities_missing(monkeypatch, tmp_path):
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending([_pending_row("f1", "c1", approve="yes")])
    meta = _meta()
    meta.pop("capabilities")  # API omitted capabilities -> cannot confirm canTrash
    trashed = _install_apply_fakes(monkeypatch, {"f1": meta})
    md_config = ModerateDeleteConfig(sheet_id="sheet123", report_csv="report.csv")

    deleted = md.apply(None, client, _apply_config(tmp_path), md_config, apply=True)

    assert trashed == []
    statuses = {r["file_id"]: r["status"] for r in client.read_pending()}
    assert statuses["f1"] == "no_access"
    assert deleted == []


def test_apply_ensures_tabs_when_applying(monkeypatch, tmp_path):
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending([_pending_row("f1", "c1", approve="yes")])
    _install_apply_fakes(monkeypatch, {"f1": _meta()})
    calls = []
    original = client.ensure_tabs
    monkeypatch.setattr(
        client, "ensure_tabs", lambda: (calls.append(True), original())[1]
    )
    md_config = ModerateDeleteConfig(sheet_id="sheet123", report_csv="report.csv")

    md.apply(None, client, _apply_config(tmp_path), md_config, apply=True)

    assert calls, "apply(--apply) must ensure tabs exist before writing"


def test_apply_ensures_tabs_before_first_trash(monkeypatch, tmp_path):
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending([_pending_row("f1", "c1", approve="yes")])
    _install_apply_fakes(monkeypatch, {"f1": _meta()})
    order = []
    original = client.ensure_tabs
    monkeypatch.setattr(
        client, "ensure_tabs", lambda: (order.append("ensure_tabs"), original())[1]
    )
    monkeypatch.setattr(
        md, "trash_file", lambda service, file_id: order.append("trash")
    )
    md_config = ModerateDeleteConfig(sheet_id="sheet123", report_csv="report.csv")

    md.apply(None, client, _apply_config(tmp_path), md_config, apply=True)

    assert "trash" in order, "approved row should have been trashed"
    assert order.index("ensure_tabs") < order.index(
        "trash"
    ), "tabs must exist before any destructive write so the audit trail is safe"


def test_apply_dry_run_does_not_ensure_tabs(monkeypatch, tmp_path):
    client, _ = _client()
    client.ensure_tabs()
    client.upsert_pending([_pending_row("f1", "c1", approve="yes")])
    _install_apply_fakes(monkeypatch, {"f1": _meta()})
    calls = []
    monkeypatch.setattr(client, "ensure_tabs", lambda: calls.append(True))
    md_config = ModerateDeleteConfig(sheet_id="sheet123", report_csv="report.csv")

    md.apply(None, client, _apply_config(tmp_path), md_config, apply=False)

    assert calls == [], "dry-run apply must not create/modify tabs"
