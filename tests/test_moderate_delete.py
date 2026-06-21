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
