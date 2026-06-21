"""Strict commenter-domain resolution for the ``moderate_delete`` command.

The Drive Comments API does not expose the email of a comment's author, only a
best-effort display name. To verify that the author of a *delete* trigger comment
belongs to a trusted domain we resolve the real email via two isolated, read-only
Google services (Approach B):

- Drive Activity API ``v2`` — ``activities().query`` over ``items/<FILE_ID>``
  surfaces ``targets[].fileComment.{legacyCommentId,legacyDiscussionId}`` (opaque
  ids compatible with Drive comment ids) and ``actors[].user.knownUser.personName``
  (``people/<ID>``).
- People API ``v1`` — ``people().get`` resolves ``people/<ID>`` to an email address.

Both services are authenticated independently (their own scopes) from the main
Drive/Sheets services, mirroring :mod:`drive_audit.sheets_client`. The existing
drive/spreadsheets scopes are left untouched.

Any missing step (no matching activity, no ``knownUser``/``personName``, no email,
no directory access) yields ``None`` — the caller treats that as a strict reject.
"""

import os
from typing import Any, Dict, List, Optional

from google.oauth2 import service_account
from googleapiclient.discovery import build
from loguru import logger

from .model import DriveConfig

ACTIVITY_SCOPES = ["https://www.googleapis.com/auth/drive.activity.readonly"]
PEOPLE_SCOPES = ["https://www.googleapis.com/auth/directory.readonly"]


def get_activity_service(config: DriveConfig):
    """Authenticate and return an isolated Drive Activity ``v2`` service."""
    if not os.path.exists(config.credentials_file):
        raise FileNotFoundError(
            f"Credentials file not found: {config.credentials_file}"
        )

    creds = service_account.Credentials.from_service_account_file(
        config.credentials_file, scopes=ACTIVITY_SCOPES
    )
    if config.delegated_user:
        creds = creds.with_subject(config.delegated_user)

    return build("driveactivity", "v2", credentials=creds)


def get_people_service(config: DriveConfig):
    """Authenticate and return an isolated People ``v1`` service."""
    if not os.path.exists(config.credentials_file):
        raise FileNotFoundError(
            f"Credentials file not found: {config.credentials_file}"
        )

    creds = service_account.Credentials.from_service_account_file(
        config.credentials_file, scopes=PEOPLE_SCOPES
    )
    if config.delegated_user:
        creds = creds.with_subject(config.delegated_user)

    return build("people", "v1", credentials=creds)


class CommenterDomainResolver:
    """Resolve the email domain of a specific comment's author (strict, cached).

    Wraps injected Drive Activity and People services so it can be unit-tested with
    in-memory fakes. ``resolve_domain(file_id, comment_id)`` returns the lower-cased
    domain (the part after ``@``) of the comment author's email, or ``None`` when any
    resolution step fails.
    """

    def __init__(self, activity_service, people_service):
        self._activity = activity_service
        self._people = people_service
        # file_id -> list of activities (one Activity query per file).
        self._activities_cache: Dict[str, List[Dict[str, Any]]] = {}
        # personName -> email (within a single pass).
        self._email_cache: Dict[str, Optional[str]] = {}

    def _query_activities(self, file_id: str) -> List[Dict[str, Any]]:
        """Query (and cache) all activities for ``items/<file_id>`` with pagination."""
        if file_id in self._activities_cache:
            return self._activities_cache[file_id]

        activities: List[Dict[str, Any]] = []
        page_token: Optional[str] = None
        while True:
            body: Dict[str, Any] = {"itemName": f"items/{file_id}"}
            if page_token:
                body["pageToken"] = page_token
            response = self._activity.activities().query(body=body).execute()
            activities.extend(response.get("activities", []) or [])
            page_token = response.get("nextPageToken")
            if not page_token:
                break

        self._activities_cache[file_id] = activities
        return activities

    @staticmethod
    def _comment_matches(target: Dict[str, Any], comment_id: str) -> bool:
        file_comment = target.get("fileComment") or {}
        if not file_comment:
            return False
        return (
            file_comment.get("legacyCommentId") == comment_id
            or file_comment.get("legacyDiscussionId") == comment_id
        )

    @staticmethod
    def _person_names(activity: Dict[str, Any]) -> List[str]:
        names: List[str] = []
        for actor in activity.get("actors", []) or []:
            known = ((actor.get("user") or {}).get("knownUser")) or {}
            person_name = known.get("personName")
            if person_name:
                names.append(person_name)
        return names

    def _find_person_name(self, file_id: str, comment_id: str) -> Optional[str]:
        """Return the actor ``personName`` for the comment matching ``comment_id``."""
        activities = self._query_activities(file_id)
        if not activities:
            logger.debug("No Drive activity for file {}", file_id)
            return None

        fallback: Optional[str] = None
        for activity in activities:
            targets = activity.get("targets", []) or []
            if not any(self._comment_matches(t, comment_id) for t in targets):
                continue
            names = self._person_names(activity)
            if not names:
                continue
            primary = activity.get("primaryActionDetail") or {}
            if "comment" in primary:
                # Prefer the comment activity itself over edits/etc.
                return names[0]
            if fallback is None:
                fallback = names[0]

        if fallback is None:
            logger.debug(
                "No knownUser actor for comment {} on file {}", comment_id, file_id
            )
        return fallback

    def _resolve_email(self, person_name: str) -> Optional[str]:
        """Resolve ``people/<ID>`` to its primary email (cached per pass)."""
        if person_name in self._email_cache:
            return self._email_cache[person_name]

        email: Optional[str] = None
        try:
            person = (
                self._people.people()
                .get(resourceName=person_name, personFields="emailAddresses")
                .execute()
            )
        except Exception as error:
            logger.debug("People lookup failed for {}: {}", person_name, error)
            self._email_cache[person_name] = None
            return None

        # Prefer the address flagged primary: the People API does not guarantee
        # ordering, and resolving a non-primary alias could match a domain the
        # author's primary identity is not actually in (weakening the filter).
        emails = person.get("emailAddresses", []) or []
        chosen = next(
            (e for e in emails if (e.get("metadata") or {}).get("primary")),
            None,
        )
        if chosen is None and emails:
            chosen = emails[0]
        if chosen:
            email = chosen.get("value")

        if not email:
            logger.debug("No email for person {}", person_name)
        self._email_cache[person_name] = email
        return email

    def resolve_domain(self, file_id: str, comment_id: str) -> Optional[str]:
        """Return the lower-cased email domain of the comment author, or ``None``.

        Fail-closed: ANY error (Activity/People API not enabled, missing delegation
        or scope, rate limiting, transport failure) resolves to ``None`` so the
        caller strictly excludes the candidate instead of aborting the whole scan.
        """
        try:
            person_name = self._find_person_name(file_id, comment_id)
            if not person_name:
                return None

            email = self._resolve_email(person_name)
            if not email or "@" not in email:
                return None

            return email.split("@")[1].lower()
        except Exception as error:
            logger.warning(
                "Strict-domain resolution failed for comment {} on file {} "
                "(treating as unresolved -> excluded): {}",
                comment_id,
                file_id,
                error,
            )
            return None
