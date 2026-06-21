from drive_audit.drive_cache import ListFolderChildrenCache
from drive_audit.drive_files import DriveFiles
from drive_audit.drive_permissions import DrivePermissions


class _FakeRequest:
    def __init__(self, response):
        self._response = response

    def execute(self):
        return self._response


class _FakeFilesList:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def list(self, **kwargs):
        self.calls.append(kwargs)
        response = self.responses.pop(0)
        return _FakeRequest(response)

    def update(self, **kwargs):
        raise AssertionError("Update should not be called on list-only fake")


class _FakeFilesCreate(_FakeFilesList):
    def __init__(self, responses=None):
        super().__init__(responses or [])
        self.create_calls = []

    def create(self, **kwargs):
        self.create_calls.append(kwargs)
        return _FakeRequest({"id": "new", "name": kwargs["body"]["name"]})


class _FakeFilesListAndUpdate(_FakeFilesList):
    def __init__(self, responses):
        super().__init__(responses)
        self.list_api = self
        self.update_calls = []

    def update(self, **kwargs):
        self.update_calls.append(kwargs)
        return _FakeRequest(
            {"id": kwargs.get("fileId"), "parents": [kwargs.get("addParents")]}
        )


class _FakeService:
    def __init__(self, files_api, comments_api=None):
        self.files_api = files_api
        self.comments_api = comments_api

    def files(self):
        return self.files_api

    def comments(self):
        return self.comments_api


class _FakeCommentsList:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def list(self, **kwargs):
        self.calls.append(kwargs)
        return _FakeRequest(self.responses.pop(0))


class _FakeFilesUpdateOnly:
    def __init__(self):
        self.update_calls = []

    def update(self, **kwargs):
        self.update_calls.append(kwargs)
        return _FakeRequest({"id": kwargs.get("fileId"), "trashed": True})


class _FakePermissions(DrivePermissions):
    def __init__(self):
        self.ensure_calls = []

    def ensure_public_permission(self, file_id: str):
        self.ensure_calls.append(file_id)
        return {"id": file_id}


def test_list_files_uses_user_drive_when_drive_id_missing():
    responses = [{"files": []}]
    files_api = _FakeFilesList(responses)
    service = _FakeService(files_api)

    list(
        DriveFiles(service, cache=ListFolderChildrenCache()).list_files("", page_size=5)
    )

    assert len(files_api.calls) == 1
    call = files_api.calls[0]
    assert call["corpora"] == "user"
    assert "driveId" not in call
    assert "includeItemsFromAllDrives" not in call
    assert "supportsAllDrives" not in call


def test_create_folder_omits_drive_scoping_when_missing_drive_id():
    files_api = _FakeFilesCreate()
    service = _FakeService(files_api)
    manager = DriveFiles(service, cache=ListFolderChildrenCache())

    created = manager.create_folder("parent", "child", "")

    assert created["id"] == "new"
    assert len(files_api.create_calls) == 1
    call = files_api.create_calls[0]
    assert call["body"]["parents"] == ["parent"]
    assert "driveId" not in call["body"]
    assert call["supportsAllDrives"] is False


def test_list_files_with_drive_id_uses_drive_corpora_and_limits_page_size():
    responses = [
        {"files": [{"id": "a"}]},
        {"files": []},
    ]
    files_api = _FakeFilesList(responses)
    service = _FakeService(files_api)

    # limit smaller than page size forces adjusted page size
    list(
        DriveFiles(service, cache=ListFolderChildrenCache()).list_files(
            "drive-123", page_size=50, limit=1
        )
    )

    assert len(files_api.calls) == 1
    call = files_api.calls[0]
    assert call["corpora"] == "drive"
    assert call["driveId"] == "drive-123"
    assert call["includeItemsFromAllDrives"] is True
    assert call["supportsAllDrives"] is True
    assert call["pageSize"] == 1


def test_list_folder_children_uses_cache(tmp_path):
    cache = ListFolderChildrenCache(tmp_path / "cache")
    responses = [
        {
            "files": [
                {
                    "id": "child",
                    "name": "Child",
                    "mimeType": "text/plain",
                    "parents": ["folder"],
                }
            ]
        },
        {"files": []},
    ]
    files_api = _FakeFilesList(responses)
    service = _FakeService(files_api)
    manager = DriveFiles(service, cache=cache)

    first = list(
        manager.list_folder_children(
            "folder", "drive", page_size=50, cache_timeout_seconds=3600
        )
    )
    second = list(
        manager.list_folder_children(
            "folder", "drive", page_size=50, cache_timeout_seconds=3600
        )
    )

    assert first == second
    assert len(files_api.calls) == 1


def test_move_file_clears_cached_children(tmp_path):
    cache = ListFolderChildrenCache(tmp_path / "cache")
    responses = [
        {
            "files": [
                {
                    "id": "child",
                    "name": "Child",
                    "mimeType": "text/plain",
                    "parents": ["source"],
                }
            ]
        },
        {"files": []},
        {
            "files": [
                {
                    "id": "child",
                    "name": "Child",
                    "mimeType": "text/plain",
                    "parents": ["source"],
                }
            ]
        },
        {
            "files": [
                {
                    "id": "moved",
                    "name": "Moved",
                    "mimeType": "text/plain",
                    "parents": ["destination"],
                }
            ]
        },
    ]
    files_api = _FakeFilesListAndUpdate(responses)
    service = _FakeService(files_api)
    manager = DriveFiles(service, cache=cache)

    list(
        manager.list_folder_children(
            "source", "drive", page_size=100, cache_timeout_seconds=3600
        )
    )
    list(
        manager.list_folder_children(
            "destination", "drive", page_size=100, cache_timeout_seconds=3600
        )
    )

    assert len(files_api.list_api.calls) == 2

    manager.move_file("file-1", "destination", ["source"], drive_id="drive")

    list(
        manager.list_folder_children(
            "source", "drive", page_size=100, cache_timeout_seconds=3600
        )
    )
    list(
        manager.list_folder_children(
            "destination", "drive", page_size=100, cache_timeout_seconds=3600
        )
    )

    assert len(files_api.list_api.calls) == 4


def test_list_comments_flattens_replies_and_paginates():
    responses = [
        {
            "comments": [
                {
                    "id": "c1",
                    "content": "delete",
                    "author": {"displayName": "Alice"},
                    "createdTime": "2026-01-01T00:00:00Z",
                    "replies": [
                        {
                            "id": "r1",
                            "content": "agreed",
                            "author": {"displayName": "Bob"},
                            "createdTime": "2026-01-02T00:00:00Z",
                        }
                    ],
                }
            ],
            "nextPageToken": "tok",
        },
        {
            "comments": [
                {
                    "id": "c2",
                    "content": "keep",
                    "author": {"displayName": "Carol"},
                    "createdTime": "2026-01-03T00:00:00Z",
                }
            ]
        },
    ]
    comments_api = _FakeCommentsList(responses)
    service = _FakeService(None, comments_api=comments_api)

    result = DriveFiles(service, cache=ListFolderChildrenCache()).list_comments(
        "file-1"
    )

    assert len(comments_api.calls) == 2
    first_call = comments_api.calls[0]
    assert first_call["fileId"] == "file-1"
    assert first_call["includeDeleted"] is False
    assert comments_api.calls[1]["pageToken"] == "tok"

    assert result == [
        {
            "comment_id": "c1",
            "content": "delete",
            "author_display_name": "Alice",
            "created_time": "2026-01-01T00:00:00Z",
        },
        {
            "comment_id": "r1",
            "content": "agreed",
            "author_display_name": "Bob",
            "created_time": "2026-01-02T00:00:00Z",
        },
        {
            "comment_id": "c2",
            "content": "keep",
            "author_display_name": "Carol",
            "created_time": "2026-01-03T00:00:00Z",
        },
    ]


def test_list_comments_handles_missing_author():
    responses = [{"comments": [{"id": "c1", "content": "x"}]}]
    comments_api = _FakeCommentsList(responses)
    service = _FakeService(None, comments_api=comments_api)

    result = DriveFiles(service, cache=ListFolderChildrenCache()).list_comments("f")

    assert result[0]["author_display_name"] == ""


def test_list_comments_reply_without_id_falls_back_to_parent_id():
    responses = [
        {
            "comments": [
                {
                    "id": "c1",
                    "content": "delete",
                    "author": {"displayName": "Alice"},
                    "createdTime": "2026-01-01T00:00:00Z",
                    "replies": [
                        {
                            "content": "agreed",
                            "author": {"displayName": "Bob"},
                            "createdTime": "2026-01-02T00:00:00Z",
                        }
                    ],
                }
            ]
        }
    ]
    comments_api = _FakeCommentsList(responses)
    service = _FakeService(None, comments_api=comments_api)

    result = DriveFiles(service, cache=ListFolderChildrenCache()).list_comments("f")

    # Reply lacks its own id, so it must fall back to the parent comment id
    # (never an empty key that would weaken the (file_id, comment_id) upsert key).
    assert [r["comment_id"] for r in result] == ["c1", "c1"]
    assert result[1]["author_display_name"] == "Bob"


def test_trash_file_sends_trashed_true_with_all_drives_support():
    files_api = _FakeFilesUpdateOnly()
    service = _FakeService(files_api)

    result = DriveFiles(service, cache=ListFolderChildrenCache()).trash_file("file-9")

    assert len(files_api.update_calls) == 1
    call = files_api.update_calls[0]
    assert call["fileId"] == "file-9"
    assert call["body"] == {"trashed": True}
    assert call["supportsAllDrives"] is True
    assert call["fields"] == "id, trashed"
    assert result == {"id": "file-9", "trashed": True}


def test_ensure_public_subdir_delegates_to_permissions(tmp_path):
    cache = ListFolderChildrenCache(tmp_path / "cache")
    files_api = _FakeFilesCreate(
        [
            {"files": []},  # First list() call (exact match query)
            {"files": []},  # Second list() call (fallback query)
        ]
    )
    service = _FakeService(files_api)
    permissions = _FakePermissions()
    manager = DriveFiles(service, cache=cache, permissions=permissions)

    folder = manager.ensure_public_subdir("parent", "public", "drive")

    assert folder["name"] == "public"
    assert permissions.ensure_calls == [folder["id"]]
