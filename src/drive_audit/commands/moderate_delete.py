"""``moderate_delete`` command: moderated file deletion driven by a ``delete``
comment and a human gate in a Google Sheet.

Actions (dispatched by ``run_moderate_delete``):

- ``scan`` — list Drive files, find those whose comments match ``comment_trigger``
  (optionally restricted to ``allowed_commenter_names``), and upsert the
  candidates into the Sheet's ``pending`` tab (idempotent by ``file_id``+``comment_id``).
- ``apply`` — trash ``pending`` rows the human gate approved (``approve`` ∈
  ``{yes, да}``), recording every deletion in the ``deleted`` tab and a CSV report.
  Dry-run by default; ``--apply`` performs the actual (reversible) trashing.
- ``report`` — rebuild the CSV report from the ``deleted`` tab.
"""

import csv
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List

from loguru import logger

from ..config_loader import build_moderate_delete_config
from ..drive_activity import (
    CommenterDomainResolver,
    get_activity_service,
    get_people_service,
)
from ..google_client import list_comments, list_files, trash_file
from ..model import DriveConfig, FileInfo, ModerateDeleteConfig
from ..scanner import build_file_tree
from ..sheets_client import DELETED_HEADERS, SheetsClient, get_sheets_service

FOLDER_MIME = "application/vnd.google-apps.folder"

# ``approve`` cell values (case-insensitive) that authorise a deletion.
APPROVE_VALUES = {"yes", "да"}


def _format_dt(value: Any) -> str:
    """Render a datetime (or anything) as a string for the Sheet."""
    if value is None:
        return ""
    try:
        return value.isoformat()
    except AttributeError:
        return str(value)


def _file_link(file_id: str) -> str:
    return f"https://drive.google.com/file/d/{file_id}/view"


def _utcnow_iso() -> str:
    """Current UTC timestamp as an ISO string (isolated so tests can patch it)."""
    return datetime.now(timezone.utc).isoformat()


def get_file_metadata(service, file_id: str) -> Dict[str, Any]:
    """Fetch the metadata needed before trashing (dates + trash capability).

    Defined locally (rather than reusing the Drive facade) so the ``apply`` action
    can request exactly ``createdTime``/``modifiedTime``/``mimeType``/``canTrash``.
    """
    return (
        service.files()
        .get(
            fileId=file_id,
            supportsAllDrives=True,
            fields="id, name, mimeType, createdTime, modifiedTime, capabilities/canTrash",
        )
        .execute()
    )


def _report_path(drive_config: DriveConfig, md_config: ModerateDeleteConfig) -> str:
    return os.path.join(drive_config.output_dir, md_config.report_csv)


def _write_report_csv(rows: List[Dict[str, Any]], output_path: str) -> None:
    """Write deletion records to ``output_path`` (same column set as the ``deleted`` tab)."""
    directory = os.path.dirname(output_path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(output_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=DELETED_HEADERS)
        writer.writeheader()
        for row in rows:
            writer.writerow({header: row.get(header, "") for header in DELETED_HEADERS})


def _is_under_roots(
    file_id: str, file_map: Dict[str, Dict[str, Any]], roots: set
) -> bool:
    """Return True when any ancestor (first-parent chain) of ``file_id`` is in ``roots``."""
    seen: set = set()
    current = file_map.get(file_id)
    while current:
        parents = current.get("parents") or []
        if not parents:
            return False
        parent_id = parents[0]
        if parent_id in roots:
            return True
        if parent_id in seen:
            return False
        seen.add(parent_id)
        current = file_map.get(parent_id)
    return False


def _candidate_row(file_info: FileInfo, entry: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "file_id": file_info.id,
        "comment_id": entry.get("comment_id", ""),
        "name": file_info.name,
        "path": file_info.location,
        "created": _format_dt(file_info.created),
        "modified": _format_dt(file_info.modified),
        "size": "" if file_info.size_bytes is None else str(file_info.size_bytes),
        "commenter": entry.get("author_display_name", "") or "",
        "comment": entry.get("content", "") or "",
        "link": _file_link(file_info.id),
        "status": "pending",
        "approve": "",
    }


def scan(
    service,
    sheets_client: SheetsClient,
    drive_config: DriveConfig,
    md_config: ModerateDeleteConfig,
    dry_run: bool = False,
    domain_resolver=None,
) -> List[Dict[str, Any]]:
    """Collect files flagged for deletion and upsert them into the ``pending`` tab.

    A file is a candidate when one of its comments (or replies) matches
    ``md_config.comment_trigger``. When ``allowed_commenter_names`` is non-empty the
    commenter's display name must be in that (best-effort, case-insensitive) set;
    otherwise no name filter is applied and the human ``approve`` gate is relied upon.

    When ``use_activity_api`` and ``allowed_commenter_domains`` are set and a
    ``domain_resolver`` is supplied, a strict domain check runs *after* the display-name
    filter: the trigger comment's author email domain (resolved via Drive Activity +
    People) must be in ``allowed_commenter_domains`` (case-insensitive). Authors whose
    domain cannot be resolved or is not allowed are excluded. Strict mode only resolves
    top-level comments: a trigger written as a *reply* is keyed by its own reply id,
    which Drive Activity does not expose, so it never resolves and is excluded.

    Folders are skipped. When ``scan_roots`` is set, only descendants of those folder
    ids are considered. ``dry_run`` logs candidates without writing to the Sheet.
    """
    raw_files = list(
        list_files(service, drive_config.drive_id, limit=drive_config.limit)
    )
    file_map = {f["id"]: f for f in raw_files if f.get("id")}
    processed = build_file_tree(raw_files, drive_config)

    roots = {root for root in md_config.scan_roots if root}
    allowed = {
        name.strip().lower()
        for name in md_config.allowed_commenter_names
        if name and name.strip()
    }
    trigger = re.compile(md_config.comment_trigger)

    strict_domain = bool(
        md_config.use_activity_api
        and md_config.allowed_commenter_domains
        and domain_resolver is not None
    )
    allowed_domains = {
        domain.strip().lower()
        for domain in md_config.allowed_commenter_domains
        if domain and domain.strip()
    }

    candidates: List[Dict[str, Any]] = []
    scanned = 0
    for file_info in processed:
        if file_info.type != "file":
            continue
        if roots and not _is_under_roots(file_info.id, file_map, roots):
            continue
        scanned += 1
        try:
            comments = list_comments(service, file_info.id)
        except Exception as error:  # pragma: no cover - defensive logging
            logger.warning(
                "Failed to list comments for {} ({}): {}",
                file_info.name,
                file_info.id,
                error,
            )
            continue

        for entry in comments:
            content = entry.get("content", "") or ""
            if not trigger.search(content):
                continue
            commenter = (entry.get("author_display_name", "") or "").strip().lower()
            if allowed and commenter not in allowed:
                continue
            if strict_domain:
                comment_id = entry.get("comment_id", "")
                domain = domain_resolver.resolve_domain(file_info.id, comment_id)
                if not domain or domain.lower() not in allowed_domains:
                    logger.info(
                        "Strict domain reject: file {} ({}) comment {} domain={}",
                        file_info.name,
                        file_info.id,
                        comment_id,
                        domain,
                    )
                    continue
            candidates.append(_candidate_row(file_info, entry))

    logger.info(
        "Scanned {} files, found {} delete candidates", scanned, len(candidates)
    )

    if dry_run:
        for candidate in candidates:
            logger.info(
                "[dry-run] candidate {} ({}) flagged by {}",
                candidate["name"],
                candidate["file_id"],
                candidate["commenter"],
            )
        return candidates

    sheets_client.ensure_tabs()
    appended = sheets_client.upsert_pending(candidates)
    logger.info(
        "Appended {} new pending rows ({} candidates this run)",
        appended,
        len(candidates),
    )
    return candidates


def _deleted_record(
    row: Dict[str, Any], meta: Dict[str, Any], deleted_at: str
) -> Dict[str, Any]:
    """Build a ``deleted``-tab/report row, taking dates from fresh metadata."""
    return {
        "file_id": row.get("file_id", ""),
        "name": meta.get("name") or row.get("name", ""),
        "path": row.get("path", ""),
        "created": meta.get("createdTime") or row.get("created", ""),
        "modified": meta.get("modifiedTime") or row.get("modified", ""),
        "deleted_at": deleted_at,
        "approved_by": row.get("approve", ""),
        "commenter": row.get("commenter", ""),
    }


def apply(
    service,
    sheets_client: SheetsClient,
    drive_config: DriveConfig,
    md_config: ModerateDeleteConfig,
    apply: bool = False,
) -> List[Dict[str, Any]]:
    """Trash approved ``pending`` rows and record every deletion.

    A row is actioned when its ``status`` is ``pending`` and the human gate set
    ``approve`` to one of :data:`APPROVE_VALUES` (case-insensitive). At most
    ``md_config.max_per_run`` rows are processed. For each, metadata is fetched
    *before* deletion so the recorded dates reflect the live file; folders and files
    where ``canTrash`` is false are skipped and marked ``no_access``. Without
    ``apply`` the function is a dry-run: it logs what would happen and writes nothing.

    Returns the list of deletion records (would-be deletions in dry-run).
    """
    if apply:
        # Guarantee both tabs exist before any real write so a missing ``deleted``
        # tab can never lose the audit trail after files have been trashed.
        sheets_client.ensure_tabs()
    pending = sheets_client.read_pending()
    approved = [
        row
        for row in pending
        if row.get("status", "").strip().lower() == "pending"
        and row.get("approve", "").strip().lower() in APPROVE_VALUES
    ]

    limit = md_config.max_per_run
    if limit and limit > 0 and len(approved) > limit:
        logger.info(
            "Limiting to max_per_run={} of {} approved rows", limit, len(approved)
        )
        approved = approved[:limit]

    deleted_rows: List[Dict[str, Any]] = []
    for row in approved:
        file_id = row.get("file_id", "")
        comment_id = row.get("comment_id", "")
        name = row.get("name", "")

        try:
            meta = get_file_metadata(service, file_id)
        except Exception as error:
            logger.warning(
                "Failed to read metadata for {} ({}): {}", name, file_id, error
            )
            if apply:
                sheets_client.update_status(file_id, comment_id, "error")
            continue

        if meta.get("mimeType") == FOLDER_MIME:
            logger.warning("Refusing to trash folder {} ({})", name, file_id)
            if apply:
                sheets_client.update_status(file_id, comment_id, "no_access")
            continue

        # Destructive op: if the capability can't be confirmed, refuse to trash.
        can_trash = (meta.get("capabilities") or {}).get("canTrash", False)
        if not can_trash:
            logger.warning("No permission to trash {} ({})", name, file_id)
            if apply:
                sheets_client.update_status(file_id, comment_id, "no_access")
            continue

        record = _deleted_record(row, meta, _utcnow_iso())

        if not apply:
            logger.info("[dry-run] would trash {} ({})", name, file_id)
            deleted_rows.append(record)
            continue

        try:
            trash_file(service, file_id)
        except Exception as error:
            logger.error("Failed to trash {} ({}): {}", name, file_id, error)
            sheets_client.update_status(file_id, comment_id, "error")
            continue

        # The file is already trashed: a failed status write-back must never stop
        # the deletion from being recorded, or the audit trail loses a real delete.
        try:
            sheets_client.update_status(file_id, comment_id, "trashed")
        except Exception as error:
            logger.error(
                "Trashed {} ({}) but failed to mark row trashed: {}",
                name,
                file_id,
                error,
            )
        deleted_rows.append(record)
        logger.info("Trashed {} ({})", name, file_id)

    total = len(deleted_rows)
    if apply and deleted_rows:
        sheets_client.append_deleted(deleted_rows, total=total)
        _write_report_csv(deleted_rows, _report_path(drive_config, md_config))

    if apply:
        logger.info("moderate_delete apply: trashed {} files", total)
    else:
        logger.info("moderate_delete dry-run: {} files would be trashed", total)
    return deleted_rows


def report(
    sheets_client: SheetsClient,
    drive_config: DriveConfig,
    md_config: ModerateDeleteConfig,
) -> List[Dict[str, Any]]:
    """Rebuild the CSV report from the ``deleted`` tab. Returns the rows written."""
    sheets_client.ensure_tabs()
    rows = sheets_client.read_deleted()
    output_path = _report_path(drive_config, md_config)
    _write_report_csv(rows, output_path)
    logger.info("Rebuilt report with {} rows -> {}", len(rows), output_path)
    return rows


def run_moderate_delete(args, config_data, drive_config, service) -> None:
    """Dispatch a ``moderate_delete`` action (``scan``/``apply``/``report``)."""
    md_config = build_moderate_delete_config(config_data)
    if not md_config.sheet_id:
        raise ValueError("commands.moderate_delete.sheet_id is required")

    sheets_service = get_sheets_service(drive_config)
    sheets_client = SheetsClient(sheets_service, md_config.sheet_id)

    action = args.action
    if action == "scan":
        domain_resolver = None
        if md_config.use_activity_api and md_config.allowed_commenter_domains:
            domain_resolver = CommenterDomainResolver(
                get_activity_service(drive_config),
                get_people_service(drive_config),
            )
        scan(
            service,
            sheets_client,
            drive_config,
            md_config,
            dry_run=getattr(args, "dry_run", False),
            domain_resolver=domain_resolver,
        )
    elif action == "apply":
        apply(
            service,
            sheets_client,
            drive_config,
            md_config,
            apply=getattr(args, "apply", False),
        )
    elif action == "report":
        report(sheets_client, drive_config, md_config)
    else:
        raise ValueError(f"Unsupported moderate_delete action: {action}")
