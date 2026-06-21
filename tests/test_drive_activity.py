"""Tests for the isolated Drive Activity / People services and CommenterDomainResolver."""

import json
from pathlib import Path

import pytest

from drive_audit.drive_activity import (
    ACTIVITY_SCOPES,
    PEOPLE_SCOPES,
    CommenterDomainResolver,
    get_activity_service,
    get_people_service,
)
from drive_audit.model import DriveConfig

# ---------------------------------------------------------------------------
# In-memory fakes
# ---------------------------------------------------------------------------


class _Executable:
    def __init__(self, result):
        self._result = result

    def execute(self):
        return self._result


class FakeActivities:
    def __init__(self, pages_by_item):
        # pages_by_item: {itemName: [page_dict, page_dict, ...]}
        self._pages_by_item = pages_by_item
        self.queries = []

    def query(self, body):
        self.queries.append(dict(body))
        item = body.get("itemName")
        token = body.get("pageToken")
        pages = self._pages_by_item.get(item, [])
        index = 0 if token is None else int(token)
        if index >= len(pages):
            return _Executable({"activities": []})
        page = dict(pages[index])
        if index + 1 < len(pages):
            page["nextPageToken"] = str(index + 1)
        return _Executable(page)


class FakeActivityService:
    def __init__(self, pages_by_item=None):
        self._activities = FakeActivities(pages_by_item or {})

    def activities(self):
        return self._activities


class FakePeople:
    def __init__(self, emails_by_person):
        self._emails_by_person = emails_by_person
        self.requests = []

    def get(self, resourceName, personFields):
        self.requests.append((resourceName, personFields))
        email = self._emails_by_person.get(resourceName)
        if email is None:
            return _Executable({})
        # A list value is treated as ready-made emailAddresses entries (so tests
        # can exercise primary/metadata ordering); a string is the simple case.
        if isinstance(email, list):
            return _Executable({"emailAddresses": email})
        return _Executable({"emailAddresses": [{"value": email}]})


class FakePeopleService:
    def __init__(self, emails_by_person=None):
        self._people = FakePeople(emails_by_person or {})

    def people(self):
        return self._people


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


# ---------------------------------------------------------------------------
# Activity / People helpers
# ---------------------------------------------------------------------------


def _comment_activity(comment_id, person_name, by_discussion=False, kind="comment"):
    file_comment = {}
    if by_discussion:
        file_comment["legacyDiscussionId"] = comment_id
    else:
        file_comment["legacyCommentId"] = comment_id
    return {
        "primaryActionDetail": {kind: {}},
        "targets": [{"fileComment": file_comment}],
        "actors": [{"user": {"knownUser": {"personName": person_name}}}],
    }


# ---------------------------------------------------------------------------
# get_activity_service / get_people_service
# ---------------------------------------------------------------------------


def test_get_activity_service_scope_version_and_subject(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "drive_audit.drive_activity.service_account.Credentials", DummyCreds
    )
    built = {}

    def fake_build(api, version, credentials):
        built["api"] = api
        built["version"] = version
        built["credentials"] = credentials
        return "activity-service"

    monkeypatch.setattr("drive_audit.drive_activity.build", fake_build)

    config = _drive_config(tmp_path, delegated_user="delegate@example.com")
    service = get_activity_service(config)

    assert service == "activity-service"
    assert built["api"] == "driveactivity"
    assert built["version"] == "v2"
    assert DummyCreds.last_scopes == ACTIVITY_SCOPES
    assert "drive.activity.readonly" in DummyCreds.last_scopes[0]
    assert getattr(built["credentials"], "subject", None) == "delegate@example.com"


def test_get_people_service_scope_version_and_subject(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "drive_audit.drive_activity.service_account.Credentials", DummyCreds
    )
    built = {}

    def fake_build(api, version, credentials):
        built["api"] = api
        built["version"] = version
        built["credentials"] = credentials
        return "people-service"

    monkeypatch.setattr("drive_audit.drive_activity.build", fake_build)

    config = _drive_config(tmp_path, delegated_user="delegate@example.com")
    service = get_people_service(config)

    assert service == "people-service"
    assert built["api"] == "people"
    assert built["version"] == "v1"
    assert DummyCreds.last_scopes == PEOPLE_SCOPES
    assert "directory.readonly" in DummyCreds.last_scopes[0]
    assert getattr(built["credentials"], "subject", None) == "delegate@example.com"


def test_get_activity_service_no_subject_when_no_delegate(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "drive_audit.drive_activity.service_account.Credentials", DummyCreds
    )
    monkeypatch.setattr(
        "drive_audit.drive_activity.build",
        lambda api, version, credentials: credentials,
    )
    config = _drive_config(tmp_path, delegated_user=None)
    creds = get_activity_service(config)
    assert getattr(creds, "subject", None) is None


def test_get_activity_service_missing_credentials(tmp_path):
    config = _drive_config(tmp_path)
    config.credentials_file = str(tmp_path / "missing.json")
    with pytest.raises(FileNotFoundError):
        get_activity_service(config)


def test_get_people_service_missing_credentials(tmp_path):
    config = _drive_config(tmp_path)
    config.credentials_file = str(tmp_path / "missing.json")
    with pytest.raises(FileNotFoundError):
        get_people_service(config)


# ---------------------------------------------------------------------------
# CommenterDomainResolver.resolve_domain
# ---------------------------------------------------------------------------


def _resolver(pages_by_item, emails_by_person):
    activity = FakeActivityService(pages_by_item)
    people = FakePeopleService(emails_by_person)
    return CommenterDomainResolver(activity, people), activity, people


def test_resolve_domain_matches_legacy_comment_id():
    resolver, _, _ = _resolver(
        {"items/F1": [{"activities": [_comment_activity("c1", "people/p1")]}]},
        {"people/p1": "alice@expertizeme.org"},
    )
    assert resolver.resolve_domain("F1", "c1") == "expertizeme.org"


def test_resolve_domain_matches_legacy_discussion_id():
    resolver, _, _ = _resolver(
        {
            "items/F1": [
                {
                    "activities": [
                        _comment_activity("d1", "people/p1", by_discussion=True)
                    ]
                }
            ]
        },
        {"people/p1": "bob@expertizeme.org"},
    )
    assert resolver.resolve_domain("F1", "d1") == "expertizeme.org"


def test_resolve_domain_lowercases_domain():
    resolver, _, _ = _resolver(
        {"items/F1": [{"activities": [_comment_activity("c1", "people/p1")]}]},
        {"people/p1": "Alice@ExpertizeMe.ORG"},
    )
    assert resolver.resolve_domain("F1", "c1") == "expertizeme.org"


def test_resolve_domain_paginates_to_second_page():
    pages = [
        {"activities": [_comment_activity("other", "people/zz")]},
        {"activities": [_comment_activity("c1", "people/p1")]},
    ]
    resolver, activity, _ = _resolver(
        {"items/F1": pages}, {"people/p1": "alice@expertizeme.org"}
    )
    assert resolver.resolve_domain("F1", "c1") == "expertizeme.org"
    # Two queries: first page (no token), second page (token "1").
    assert len(activity.activities().queries) == 2
    assert activity.activities().queries[1]["pageToken"] == "1"


def test_resolve_domain_caches_activity_query_per_file():
    resolver, activity, _ = _resolver(
        {"items/F1": [{"activities": [_comment_activity("c1", "people/p1")]}]},
        {"people/p1": "alice@expertizeme.org"},
    )
    resolver.resolve_domain("F1", "c1")
    resolver.resolve_domain("F1", "c1")
    # Single page queried once thanks to the per-file cache.
    assert len(activity.activities().queries) == 1


def test_resolve_domain_caches_email_per_person():
    resolver, _, people = _resolver(
        {
            "items/F1": [
                {
                    "activities": [
                        _comment_activity("c1", "people/p1"),
                        _comment_activity("c2", "people/p1"),
                    ]
                }
            ]
        },
        {"people/p1": "alice@expertizeme.org"},
    )
    resolver.resolve_domain("F1", "c1")
    resolver.resolve_domain("F1", "c2")
    assert len(people.people().requests) == 1


def test_resolve_domain_prefers_comment_primary_action():
    pages = [
        {
            "activities": [
                _comment_activity("c1", "people/editor", kind="edit"),
                _comment_activity("c1", "people/commenter", kind="comment"),
            ]
        }
    ]
    resolver, _, _ = _resolver(
        {"items/F1": pages},
        {
            "people/editor": "editor@other.com",
            "people/commenter": "alice@expertizeme.org",
        },
    )
    assert resolver.resolve_domain("F1", "c1") == "expertizeme.org"


def test_resolve_domain_prefers_primary_email_over_alias():
    pages = [{"activities": [_comment_activity("c1", "people/p1", kind="comment")]}]
    resolver, _, _ = _resolver(
        {"items/F1": pages},
        {
            "people/p1": [
                {"value": "alias@other.com"},
                {"value": "alice@expertizeme.org", "metadata": {"primary": True}},
            ]
        },
    )
    assert resolver.resolve_domain("F1", "c1") == "expertizeme.org"


def test_resolve_domain_falls_back_to_first_email_when_no_primary():
    pages = [{"activities": [_comment_activity("c1", "people/p1", kind="comment")]}]
    resolver, _, _ = _resolver(
        {"items/F1": pages},
        {
            "people/p1": [
                {"value": "alice@expertizeme.org"},
                {"value": "alias@other.com"},
            ]
        },
    )
    assert resolver.resolve_domain("F1", "c1") == "expertizeme.org"


def test_resolve_domain_falls_back_to_non_comment_action():
    pages = [{"activities": [_comment_activity("c1", "people/p1", kind="edit")]}]
    resolver, _, _ = _resolver(
        {"items/F1": pages}, {"people/p1": "alice@expertizeme.org"}
    )
    assert resolver.resolve_domain("F1", "c1") == "expertizeme.org"


def test_resolve_domain_none_when_no_activity():
    resolver, _, people = _resolver({"items/F1": []}, {})
    assert resolver.resolve_domain("F1", "c1") is None
    assert people.people().requests == []


def test_resolve_domain_none_when_no_matching_comment():
    resolver, _, _ = _resolver(
        {"items/F1": [{"activities": [_comment_activity("other", "people/p1")]}]},
        {"people/p1": "alice@expertizeme.org"},
    )
    assert resolver.resolve_domain("F1", "c1") is None


def test_resolve_domain_none_when_no_known_user():
    activity = {
        "primaryActionDetail": {"comment": {}},
        "targets": [{"fileComment": {"legacyCommentId": "c1"}}],
        "actors": [{"user": {}}],  # no knownUser
    }
    resolver, _, _ = _resolver({"items/F1": [{"activities": [activity]}]}, {})
    assert resolver.resolve_domain("F1", "c1") is None


def test_resolve_domain_none_when_person_has_no_email():
    resolver, _, _ = _resolver(
        {"items/F1": [{"activities": [_comment_activity("c1", "people/p1")]}]},
        {},  # people.get returns no emailAddresses
    )
    assert resolver.resolve_domain("F1", "c1") is None


def test_resolve_domain_none_when_email_has_no_domain():
    resolver, _, _ = _resolver(
        {"items/F1": [{"activities": [_comment_activity("c1", "people/p1")]}]},
        {"people/p1": "no-at-sign"},
    )
    assert resolver.resolve_domain("F1", "c1") is None


def test_resolve_domain_none_when_target_not_a_comment():
    activity = {
        "primaryActionDetail": {"comment": {}},
        "targets": [{"driveItem": {"name": "items/F1"}}],
        "actors": [{"user": {"knownUser": {"personName": "people/p1"}}}],
    }
    resolver, _, _ = _resolver(
        {"items/F1": [{"activities": [activity]}]},
        {"people/p1": "alice@expertizeme.org"},
    )
    assert resolver.resolve_domain("F1", "c1") is None


# ---------------------------------------------------------------------------
# Fail-closed on API exceptions (Activity / People errors -> excluded)
# ---------------------------------------------------------------------------


class _RaisingActivities:
    def query(self, body):
        raise RuntimeError("activity 403: API not enabled")


class _RaisingActivityService:
    def activities(self):
        return _RaisingActivities()


class _RaisingPeople:
    def __init__(self):
        self.requests = []

    def get(self, resourceName, personFields):
        self.requests.append((resourceName, personFields))
        raise RuntimeError("people 429: rate limited")


class _RaisingPeopleService:
    def __init__(self):
        self._people = _RaisingPeople()

    def people(self):
        return self._people


def test_resolve_domain_fails_closed_when_activity_query_raises():
    # Activity API error must NOT propagate (which would abort the whole scan):
    # it resolves to None so the candidate is strictly excluded.
    resolver = CommenterDomainResolver(
        _RaisingActivityService(),
        FakePeopleService({"people/p1": "a@expertizeme.org"}),
    )
    assert resolver.resolve_domain("F1", "c1") is None


def test_resolve_domain_fails_closed_when_people_get_raises():
    activity = FakeActivityService(
        {"items/F1": [{"activities": [_comment_activity("c1", "people/p1")]}]}
    )
    people = _RaisingPeopleService()
    resolver = CommenterDomainResolver(activity, people)

    assert resolver.resolve_domain("F1", "c1") is None
    # The failed People lookup is cached as None -> a second resolve does not re-hit.
    assert resolver.resolve_domain("F1", "c1") is None
    assert len(people._people.requests) == 1


def test_resolve_domain_excludes_reply_trigger_comment_id():
    # A trigger written as a *reply* is keyed by its own reply id, which Drive
    # Activity never exposes via legacyCommentId/legacyDiscussionId -> no match
    # -> None -> excluded (documented strict-mode limitation).
    resolver, _activity, people = _resolver(
        {"items/F1": [{"activities": [_comment_activity("c1", "people/p1")]}]},
        {"people/p1": "a@expertizeme.org"},
    )
    assert resolver.resolve_domain("F1", "reply-r1") is None
    # short-circuits before People when no activity matches the comment id
    assert people._people.requests == []
