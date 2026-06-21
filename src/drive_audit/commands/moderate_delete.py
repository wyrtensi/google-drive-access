"""``moderate_delete`` command: moderated file deletion driven by a ``delete``
comment and a human gate in a Google Sheet.

Actions (dispatched by ``run_moderate_delete``):

- ``scan`` — list Drive files, find those whose comments match ``comment_trigger``
  (optionally restricted to ``allowed_commenter_names``), and upsert the
  candidates into the Sheet's ``pending`` tab (idempotent by ``file_id``+``comment_id``).
- ``apply`` / ``report`` — added in a later task.
"""

import re
from typing import Any, Dict, List

from loguru import logger

from ..config_loader import build_moderate_delete_config
from ..google_client import list_comments, list_files
from ..model import DriveConfig, FileInfo, ModerateDeleteConfig
from ..scanner import build_file_tree
from ..sheets_client import SheetsClient, get_sheets_service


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
) -> List[Dict[str, Any]]:
    """Collect files flagged for deletion and upsert them into the ``pending`` tab.

    A file is a candidate when one of its comments (or replies) matches
    ``md_config.comment_trigger``. When ``allowed_commenter_names`` is non-empty the
    commenter's display name must be in that (best-effort, case-insensitive) set;
    otherwise no name filter is applied and the human ``approve`` gate is relied upon.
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


def run_moderate_delete(args, config_data, drive_config, service) -> None:
    """Dispatch a ``moderate_delete`` action (``scan``/``apply``/``report``)."""
    md_config = build_moderate_delete_config(config_data)
    if not md_config.sheet_id:
        raise ValueError("commands.moderate_delete.sheet_id is required")

    sheets_service = get_sheets_service(drive_config)
    sheets_client = SheetsClient(sheets_service, md_config.sheet_id)

    action = args.action
    if action == "scan":
        scan(
            service,
            sheets_client,
            drive_config,
            md_config,
            dry_run=getattr(args, "dry_run", False),
        )
    else:
        raise ValueError(f"Unsupported moderate_delete action: {action}")
