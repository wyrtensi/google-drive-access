"""Narrow Google Sheets API client for the ``moderate_delete`` command.

Isolated from the Drive service: a dedicated Sheets ``v4`` service authenticated
with the ``spreadsheets`` scope (plus the same delegated-user impersonation as the
Drive service). The :class:`SheetsClient` exposes only the handful of operations the
command needs against the two tabs ``pending`` and ``deleted``.
"""

import os
from typing import Any, Dict, List, Optional

from google.oauth2 import service_account
from googleapiclient.discovery import build
from loguru import logger

from .model import DriveConfig

SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

PENDING_TAB = "pending"
DELETED_TAB = "deleted"

PENDING_HEADERS = [
    "file_id",
    "comment_id",
    "name",
    "path",
    "created",
    "modified",
    "size",
    "commenter",
    "comment",
    "link",
    "status",
    "approve",
]
DELETED_HEADERS = [
    "file_id",
    "name",
    "path",
    "created",
    "modified",
    "deleted_at",
    "approved_by",
    "commenter",
]

# Statuses that mark a pending row as already handled. New scan candidates that
# collide (by key) with such rows must not be re-appended.
TERMINAL_STATUSES = {"trashed", "rejected"}


def get_sheets_service(config: DriveConfig):
    """Authenticate and return an isolated Google Sheets ``v4`` service."""
    if not os.path.exists(config.credentials_file):
        raise FileNotFoundError(
            f"Credentials file not found: {config.credentials_file}"
        )

    creds = service_account.Credentials.from_service_account_file(
        config.credentials_file, scopes=SHEETS_SCOPES
    )
    if config.delegated_user:
        creds = creds.with_subject(config.delegated_user)

    return build("sheets", "v4", credentials=creds)


def _column_letter(index: int) -> str:
    """Return the A1 column letter for a zero-based column index (0 -> ``A``)."""
    letters = ""
    index += 1
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


class SheetsClient:
    """Thin wrapper over the Sheets ``values``/``batchUpdate`` operations."""

    def __init__(self, service, sheet_id: str):
        self._service = service
        self._sheet_id = sheet_id

    def _values(self):
        return self._service.spreadsheets().values()

    def _read_values(self, tab: str) -> List[List[str]]:
        response = self._values().get(spreadsheetId=self._sheet_id, range=tab).execute()
        return response.get("values", [])

    @staticmethod
    def _rows_as_dicts(
        values: List[List[str]], headers: List[str]
    ) -> List[Dict[str, str]]:
        if not values:
            return []
        actual_headers = values[0]
        rows: List[Dict[str, str]] = []
        for raw in values[1:]:
            rows.append(
                {
                    header: (raw[idx] if idx < len(raw) else "")
                    for idx, header in enumerate(actual_headers)
                }
            )
        return rows

    def ensure_tabs(self) -> None:
        """Create ``pending``/``deleted`` tabs with header rows if they are absent."""
        meta = self._service.spreadsheets().get(spreadsheetId=self._sheet_id).execute()
        existing = {
            sheet.get("properties", {}).get("title") for sheet in meta.get("sheets", [])
        }

        requests = []
        to_initialize = []
        for tab, headers in (
            (PENDING_TAB, PENDING_HEADERS),
            (DELETED_TAB, DELETED_HEADERS),
        ):
            if tab not in existing:
                requests.append({"addSheet": {"properties": {"title": tab}}})
                to_initialize.append((tab, headers))

        if not requests:
            return

        self._service.spreadsheets().batchUpdate(
            spreadsheetId=self._sheet_id, body={"requests": requests}
        ).execute()
        for tab, headers in to_initialize:
            self._values().update(
                spreadsheetId=self._sheet_id,
                range=f"{tab}!A1",
                valueInputOption="RAW",
                body={"values": [headers]},
            ).execute()
        logger.info("Initialized sheet tabs: {}", [tab for tab, _ in to_initialize])

    def read_pending(self) -> List[Dict[str, str]]:
        """Return the ``pending`` data rows as dicts keyed by their headers."""
        return self._rows_as_dicts(self._read_values(PENDING_TAB), PENDING_HEADERS)

    def upsert_pending(self, rows: List[Dict[str, Any]]) -> int:
        """Append candidate rows, skipping keys already present in ``pending``.

        The key is ``(file_id, comment_id)``. Existing rows — including ones with a
        terminal status (``trashed``/``rejected``) — are treated as present, so a
        re-scan never resurrects an already-handled candidate. Returns the number of
        rows actually appended.
        """
        existing = self.read_pending()
        existing_keys = {
            (row.get("file_id", ""), row.get("comment_id", "")) for row in existing
        }

        new_values: List[List[str]] = []
        for row in rows:
            key = (str(row.get("file_id", "")), str(row.get("comment_id", "")))
            if key in existing_keys:
                continue
            existing_keys.add(key)
            new_values.append([str(row.get(header, "")) for header in PENDING_HEADERS])

        if new_values:
            self._values().append(
                spreadsheetId=self._sheet_id,
                range=PENDING_TAB,
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": new_values},
            ).execute()
        return len(new_values)

    def update_status(self, file_id: str, comment_id: str, status: str) -> bool:
        """Write ``status`` back to the matching ``pending`` row. Returns success."""
        values = self._read_values(PENDING_TAB)
        if not values:
            return False
        headers = values[0]
        try:
            fid_idx = headers.index("file_id")
            cid_idx = headers.index("comment_id")
            status_idx = headers.index("status")
        except ValueError:
            return False

        for offset, raw in enumerate(values[1:]):
            fid = raw[fid_idx] if fid_idx < len(raw) else ""
            cid = raw[cid_idx] if cid_idx < len(raw) else ""
            if fid == file_id and cid == comment_id:
                row_number = offset + 2  # +1 for header, +1 for 1-based rows
                cell = f"{PENDING_TAB}!{_column_letter(status_idx)}{row_number}"
                self._values().update(
                    spreadsheetId=self._sheet_id,
                    range=cell,
                    valueInputOption="RAW",
                    body={"values": [[status]]},
                ).execute()
                return True
        return False

    def read_deleted(self) -> List[Dict[str, str]]:
        """Return the ``deleted`` data rows as dicts keyed by their headers."""
        return self._rows_as_dicts(self._read_values(DELETED_TAB), DELETED_HEADERS)

    def append_deleted(
        self, rows: List[Dict[str, Any]], total: Optional[int] = None
    ) -> int:
        """Append deletion records to the ``deleted`` tab. Returns rows appended."""
        if not rows:
            return 0
        values = [
            [str(row.get(header, "")) for header in DELETED_HEADERS] for row in rows
        ]
        self._values().append(
            spreadsheetId=self._sheet_id,
            range=DELETED_TAB,
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": values},
        ).execute()
        if total is not None:
            logger.info(
                "Appended {} rows to deleted (run total {})", len(values), total
            )
        return len(values)
