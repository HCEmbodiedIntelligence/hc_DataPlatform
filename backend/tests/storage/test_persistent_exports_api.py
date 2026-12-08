from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.storage.models import PersistentExportItem
from hc_data_platform.storage.repository import InMemoryStorageRepository
from hc_data_platform.storage.router import get_storage_governance_service, router
from hc_data_platform.storage.service import StorageGovernanceService

NOW = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)


class FakePersistentExportStore:
    def __init__(self, items: list[PersistentExportItem]) -> None:
        self.items = {item.object_key: item for item in items}

    def list_prefix(self, prefix: str) -> tuple[PersistentExportItem, ...]:
        return tuple(item for key, item in self.items.items() if key.startswith(prefix))

    def head(self, object_key: str) -> PersistentExportItem | None:
        return self.items.get(object_key)

    def delete(self, object_key: str) -> None:
        self.items.pop(object_key, None)


class FakeUsageReader:
    def __init__(self) -> None:
        self.invalidated: list[str] = []

    def invalidate(self, project_id: str) -> None:
        self.invalidated.append(project_id)


def _auth(capabilities: frozenset[str], *, project: str = "project-a") -> AuthContext:
    return AuthContext(
        subject_id="storage-operator",
        organization_ids=frozenset({"org-a"}),
        project_ids=frozenset({project}),
        region_codes=frozenset({"cn-east"}),
        capabilities=capabilities,
        scope_pairs=frozenset({(project, "cn-east")}),
        organization_scope_triples=frozenset({("org-a", project, "cn-east")}),
        organization_scoped_capabilities=frozenset(
            {("org-a", project, cap) for cap in capabilities}
        ),
    )


def _client(auth: AuthContext | None, service: StorageGovernanceService) -> TestClient:
    app = FastAPI()

    @app.exception_handler(ProblemException)
    async def handle_problem(_request: Request, exc: ProblemException) -> JSONResponse:
        return JSONResponse(exc.problem.model_dump(mode="json"), status_code=exc.problem.status)

    if auth is not None:

        @app.middleware("http")
        async def install_auth(request: Request, call_next: Any) -> Any:
            request.state.auth_context = auth
            request.state.request_id = "req-persistent-export"
            token = bind_request_context(
                RequestContext(
                    organization_id=request.headers.get("X-Organization-Id"),
                    project_id=request.headers.get("X-Project-Id"),
                    region_code=request.headers.get("X-Region-Code"),
                    subject_id=auth.subject_id,
                    request_id="req-persistent-export",
                    service_identity=auth.service_identity,
                )
            )
            try:
                return await call_next(request)
            finally:
                reset_request_context(token)

    app.include_router(router)
    app.dependency_overrides[get_storage_governance_service] = lambda: service
    return TestClient(app)


def test_list_and_delete_persistent_exports_enforces_scope_and_audits() -> None:
    repo = InMemoryStorageRepository()
    usage_reader = FakeUsageReader()
    items = [
        PersistentExportItem(
            object_key="exports/org-a/project-a/cn-east/id-1/export-a.zip",
            filename="export-a.zip",
            size_bytes=2048,
            last_modified=NOW,
            oss_uri="oss://bucket/exports/org-a/project-a/cn-east/id-1/export-a.zip",
        ),
        PersistentExportItem(
            object_key="exports/org-a/project-b/cn-east/id-2/other.zip",
            filename="other.zip",
            size_bytes=4096,
            last_modified=NOW,
            oss_uri="oss://bucket/exports/org-a/project-b/cn-east/id-2/other.zip",
        ),
    ]
    store = FakePersistentExportStore(items)
    service = StorageGovernanceService(
        repo,
        task_usage_reader=usage_reader,  # type: ignore[arg-type]
        persistent_export_store=store,
        clock=lambda: NOW,
    )
    headers = {
        "X-Organization-Id": "org-a",
        "X-Project-Id": "project-a",
        "X-Region-Code": "cn-east",
    }

    # Unauthenticated rejected
    assert (
        _client(None, service)
        .get("/api/v1/projects/project-a/storage/persistent-exports", headers=headers)
        .status_code
        == 401
    )

    # Read capability lists only project-a exports
    read_client = _client(_auth(frozenset({"storage.overview.read"})), service)
    listed = read_client.get(
        "/api/v1/projects/project-a/storage/persistent-exports", headers=headers
    )
    assert listed.status_code == 200
    assert [i["filename"] for i in listed.json()["items"]] == ["export-a.zip"]

    # Read-only cannot delete
    forbidden_del = read_client.delete(
        "/api/v1/projects/project-a/storage/persistent-exports",
        params={"object_key": "exports/org-a/project-a/cn-east/id-1/export-a.zip"},
        headers=headers,
    )
    assert forbidden_del.status_code == 403
    assert forbidden_del.json()["code"] == "CAPABILITY_REQUIRED"

    manage_client = _client(
        _auth(frozenset({"storage.overview.read", "storage.lifecycle.manage"})),
        service,
    )

    # Path traversal rejected with 400
    for bad_key in (
        "exports/org-a/project-a/cn-east/../project-b/cn-east/id-2/other.zip",
        "exports/org-a/project-a/cn-east//export-a.zip",
        "/exports/org-a/project-a/cn-east/id-1/export-a.zip",
        "exports\\org-a\\a.zip",
    ):
        bad = manage_client.delete(
            "/api/v1/projects/project-a/storage/persistent-exports",
            params={"object_key": bad_key},
            headers=headers,
        )
        assert bad.status_code == 400
        assert bad.json()["code"] == "INVALID_PERSISTENT_EXPORT_KEY"

    # Cross-tenant key rejected with 403
    cross = manage_client.delete(
        "/api/v1/projects/project-a/storage/persistent-exports",
        params={"object_key": "exports/org-a/project-b/cn-east/id-2/other.zip"},
        headers=headers,
    )
    assert cross.status_code == 403
    assert cross.json()["code"] == "PERSISTENT_EXPORT_SCOPE_DENIED"
    assert "exports/org-a/project-b/cn-east/id-2/other.zip" in store.items

    # Valid delete succeeds, invalidates usage cache, and records audit
    deleted = manage_client.delete(
        "/api/v1/projects/project-a/storage/persistent-exports",
        params={"object_key": "exports/org-a/project-a/cn-east/id-1/export-a.zip"},
        headers=headers,
    )
    assert deleted.status_code == 200
    assert deleted.json() == {
        "project_id": "project-a",
        "object_key": "exports/org-a/project-a/cn-east/id-1/export-a.zip",
        "reclaimed_bytes": 2048,
    }
    assert "exports/org-a/project-a/cn-east/id-1/export-a.zip" not in store.items
    assert usage_reader.invalidated == ["project-a"]

    audits = repo.list_audit(project_id="project-a", anchor_audit_id=None, before=False, limit=10)
    assert [a.action for a in audits] == ["storage.persistent_export.deleted"]
    assert audits[0].details == {
        "object_key": "exports/org-a/project-a/cn-east/id-1/export-a.zip",
        "reclaimed_bytes": 2048,
    }

    # Deleting again returns 404
    missing = manage_client.delete(
        "/api/v1/projects/project-a/storage/persistent-exports",
        params={"object_key": "exports/org-a/project-a/cn-east/id-1/export-a.zip"},
        headers=headers,
    )
    assert missing.status_code == 404
    assert missing.json()["code"] == "PERSISTENT_EXPORT_NOT_FOUND"
