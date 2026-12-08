from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from hc_data_platform.core.app import create_app
from hc_data_platform.core.config import Settings
from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.core.health import ReadinessProbe
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.storage.inventory import StorageInventorySnapshotProducer
from hc_data_platform.storage.repository import InMemoryStorageRepository
from hc_data_platform.storage.router import get_storage_governance_service, router
from hc_data_platform.storage.service import StorageGovernanceService

from .test_inventory_producer import Catalog, Provider


class ReadyProbe:
    async def check(self) -> None:
        return None


def app_with_auth(auth: AuthContext | None) -> FastAPI:
    app = FastAPI()

    @app.exception_handler(ProblemException)
    async def handle_problem(_request: Request, exc: ProblemException) -> JSONResponse:
        return JSONResponse(exc.problem.model_dump(mode="json"), status_code=exc.problem.status)

    if auth is not None:

        @app.middleware("http")
        async def install_auth(request: Request, call_next: Any) -> Any:
            request.state.auth_context = auth
            request.state.request_id = "request-router-test"
            token = bind_request_context(
                RequestContext(
                    organization_id=request.headers.get("X-Organization-Id"),
                    project_id=request.headers.get("X-Project-Id"),
                    region_code=request.headers.get("X-Region-Code"),
                    subject_id=auth.subject_id,
                    request_id="request-router-test",
                    service_identity=auth.service_identity,
                )
            )
            try:
                return await call_next(request)
            finally:
                reset_request_context(token)

    app.include_router(router)
    return app


def test_storage_router_requires_auth_and_exact_service_scope() -> None:
    path = "/api/v1/projects/project-a/storage/lifecycle-policies"
    assert TestClient(app_with_auth(None)).get(path).status_code == 401

    wrong_scope = AuthContext(
        subject_id="worker",
        capabilities=frozenset({"storage.lifecycle.read"}),
        project_ids=frozenset({"project-b"}),
        region_codes=frozenset(),
        service_identity=True,
        scope_pairs=frozenset({("project-b", None)}),
        organization_ids=frozenset({"organization-a"}),
        organization_scope_triples=frozenset({("organization-a", "project-b", None)}),
        organization_scoped_capabilities=frozenset(
            {("organization-a", "project-b", "storage.lifecycle.read")}
        ),
    )
    denied = TestClient(app_with_auth(wrong_scope)).get(
        path,
        headers={"X-Organization-Id": "organization-a", "X-Project-Id": "project-a"},
    )
    assert denied.status_code == 403
    assert denied.json()["code"] == "ORGANIZATION_SCOPE_DENIED"


def test_storage_router_enforces_page_capabilities_and_private_read_cache_headers() -> None:
    read_auth = AuthContext(
        subject_id="storage-reader",
        organization_ids=frozenset({"organization-a"}),
        project_ids=frozenset({"project-a"}),
        region_codes=frozenset(),
        capabilities=frozenset({"storage.lifecycle.read"}),
        scope_pairs=frozenset({("project-a", None)}),
        organization_scope_triples=frozenset({("organization-a", "project-a", None)}),
        organization_scoped_capabilities=frozenset(
            {("organization-a", "project-a", "storage.lifecycle.read")}
        ),
    )
    response = TestClient(app_with_auth(read_auth)).get(
        "/api/v1/projects/project-a/storage/lifecycle-policies",
        headers={"X-Organization-Id": "organization-a", "X-Project-Id": "project-a"},
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"

    wrong_capability = AuthContext(
        subject_id="storage-overview-only",
        organization_ids=frozenset({"organization-a"}),
        project_ids=frozenset({"project-a"}),
        region_codes=frozenset(),
        capabilities=frozenset({"storage.overview.read"}),
        scope_pairs=frozenset({("project-a", None)}),
        organization_scope_triples=frozenset({("organization-a", "project-a", None)}),
        organization_scoped_capabilities=frozenset(
            {("organization-a", "project-a", "storage.overview.read")}
        ),
    )
    denied = TestClient(app_with_auth(wrong_capability)).get(
        "/api/v1/projects/project-a/storage/lifecycle-policies",
        headers={"X-Organization-Id": "organization-a", "X-Project-Id": "project-a"},
    )
    assert denied.status_code == 403
    assert denied.json()["code"] == "CAPABILITY_REQUIRED"


def test_generated_inventory_serves_capacity_and_history_without_cross_project_leakage() -> None:
    service = StorageGovernanceService(
        InMemoryStorageRepository(), cursor_secret="router-inventory-test"
    )
    snapshot = StorageInventorySnapshotProducer(Catalog(), Provider(), service).run(
        project_id="project-inventory"
    )
    auth = AuthContext(
        subject_id="storage-inventory-reader",
        organization_ids=frozenset({"organization-a"}),
        project_ids=frozenset({"project-inventory", "project-other"}),
        region_codes=frozenset(),
        capabilities=frozenset({"storage.overview.read"}),
        scope_pairs=frozenset({("project-inventory", None), ("project-other", None)}),
        organization_scope_triples=frozenset(
            {
                ("organization-a", "project-inventory", None),
                ("organization-a", "project-other", None),
            }
        ),
        organization_scoped_capabilities=frozenset(
            {
                ("organization-a", "project-inventory", "storage.overview.read"),
                ("organization-a", "project-other", "storage.overview.read"),
            }
        ),
    )
    app = app_with_auth(auth)
    app.dependency_overrides[get_storage_governance_service] = lambda: service
    client = TestClient(app)

    capacity = client.get(
        "/api/v1/projects/project-inventory/storage/capacity",
        headers={
            "X-Organization-Id": "organization-a",
            "X-Project-Id": "project-inventory",
        },
    )
    history = client.get(
        "/api/v1/projects/project-inventory/storage/capacity/history",
        headers={
            "X-Organization-Id": "organization-a",
            "X-Project-Id": "project-inventory",
        },
    )
    other = client.get(
        "/api/v1/projects/project-other/storage/capacity",
        headers={"X-Organization-Id": "organization-a", "X-Project-Id": "project-other"},
    )

    assert capacity.status_code == 200
    assert capacity.json()["snapshot_id"] == snapshot.snapshot_id
    assert history.status_code == 200
    assert history.json()["items"][0]["snapshot_id"] == snapshot.snapshot_id
    assert other.status_code == 404
    assert other.json()["code"] == "CAPACITY_SNAPSHOT_NOT_FOUND"
    assert snapshot.snapshot_id not in other.text


def test_storage_router_preserves_the_verified_organization_and_region_scope() -> None:
    auth = AuthContext(
        subject_id="organization-storage-reader",
        project_ids=frozenset({"project-a"}),
        region_codes=frozenset({"region-a"}),
        organization_ids=frozenset({"organization-a"}),
        scope_pairs=frozenset({("project-a", "region-a")}),
        scoped_capabilities=frozenset({("project-a", "storage.lifecycle.read")}),
        organization_scope_triples=frozenset({("organization-a", "project-a", "region-a")}),
        organization_scoped_capabilities=frozenset(
            {("organization-a", "project-a", "storage.lifecycle.read")}
        ),
    )
    headers = {
        "X-Organization-Id": "organization-a",
        "X-Project-Id": "project-a",
        "X-Region-Code": "region-a",
    }
    response = TestClient(app_with_auth(auth)).get(
        "/api/v1/projects/project-a/storage/lifecycle-policies",
        headers=headers,
    )
    assert response.status_code == 200

    denied = TestClient(app_with_auth(auth)).get(
        "/api/v1/projects/project-a/storage/lifecycle-policies",
        headers={**headers, "X-Organization-Id": "organization-b"},
    )
    assert denied.status_code == 403
    assert denied.json()["code"] == "ORGANIZATION_SCOPE_DENIED"


def test_runtime_openapi_has_storage_object_and_approval_bound_execution_contract() -> None:
    ready: ReadinessProbe = ReadyProbe()
    app = create_app(
        settings=Settings(environment="test", runtime_backend="memory"),
        readiness_probes={
            "postgresql": ready,
            "temporal": ready,
            "object_storage": ready,
        },
    )
    document = app.openapi()
    storage_paths = {path: item for path, item in document["paths"].items() if "/storage/" in path}
    assert set(storage_paths) == {
        "/api/v1/projects/{project_id}/storage/task-usage",
        "/api/v1/projects/{project_id}/storage/task-usage/files",
        "/api/v1/projects/{project_id}/storage/persistent-exports",
        "/api/v1/projects/{project_id}/storage/cache-cleanup/preview",
        "/api/v1/projects/{project_id}/storage/cache-cleanup:run",
        "/api/v1/projects/{project_id}/storage/capacity",
        "/api/v1/projects/{project_id}/storage/capacity/history",
        "/api/v1/projects/{project_id}/storage/capacity/portfolio",
        "/api/v1/projects/{project_id}/storage/inventory",
        "/api/v1/projects/{project_id}/storage/lifecycle-audit",
        "/api/v1/projects/{project_id}/storage/lifecycle-policies",
        "/api/v1/projects/{project_id}/storage/lifecycle-policies/{policy_id}",
        "/api/v1/projects/{project_id}/storage/lifecycle-policies/{policy_id}/enable",
        "/api/v1/projects/{project_id}/storage/lifecycle-policies/{policy_id}/pause",
    }
    serialized = str(storage_paths).lower()
    forbidden_fragments = ("simulat", "impact-preview")
    assert all(fragment not in serialized for fragment in forbidden_fragments)
    assert (
        storage_paths["/api/v1/projects/{project_id}/storage/persistent-exports"]["get"][
            "operationId"
        ]
        == "listPersistentExports"
    )
    assert (
        storage_paths["/api/v1/projects/{project_id}/storage/persistent-exports"]["delete"][
            "operationId"
        ]
        == "deletePersistentExport"
    )

    history = storage_paths["/api/v1/projects/{project_id}/storage/capacity/history"]["get"]
    assert history["operationId"] == "getStorageCapacityHistory"
    assert {parameter["name"] for parameter in history["parameters"]} == {
        "project_id",
        "from",
        "to",
    }
    assert history["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "CapacityHistory"
    )

    schemas = document["components"]["schemas"]
    category = schemas["BusinessCapacityCategory"]
    assert category["enum"] == [
        "RAW",
        "ANNOTATION_COMPLETE",
        "PENDING_ANNOTATION",
        "ISSUE_DATA",
    ]
    actions = schemas["LifecyclePolicyAction"]["enum"]
    assert "DELETE" not in " ".join(actions)
    assert "ABORT" not in " ".join(actions)

    # Keep the assertion tied to runtime OpenAPI, not an external frontend draft.
    router_source = Path(__file__).resolve().parents[2] / "src/hc_data_platform/storage/router.py"
    assert router_source.is_file()


def test_lifecycle_policies_route_accepts_query_filters() -> None:
    service = StorageGovernanceService(
        InMemoryStorageRepository(), cursor_secret="router-filter-test"
    )
    auth = AuthContext(
        subject_id="storage-manager",
        organization_ids=frozenset({"organization-a"}),
        project_ids=frozenset({"project-a"}),
        region_codes=frozenset(),
        capabilities=frozenset({"storage.lifecycle.read", "storage.lifecycle.manage"}),
        scope_pairs=frozenset({("project-a", None)}),
        organization_scope_triples=frozenset({("organization-a", "project-a", None)}),
        organization_scoped_capabilities=frozenset(
            {
                ("organization-a", "project-a", "storage.lifecycle.read"),
                ("organization-a", "project-a", "storage.lifecycle.manage"),
            }
        ),
    )
    app = app_with_auth(auth)
    app.dependency_overrides[get_storage_governance_service] = lambda: service
    client = TestClient(app)
    headers = {
        "X-Organization-Id": "organization-a",
        "X-Project-Id": "project-a",
    }
    created = client.post(
        "/api/v1/projects/project-a/storage/lifecycle-policies",
        headers={**headers, "Idempotency-Key": "create-filter-policy"},
        json={
            "name": "Preview Cache Policy",
            "business_category": "PENDING_ANNOTATION",
            "object_role": "REBUILDABLE_DERIVATIVE",
            "action": "CLEAN_REBUILDABLE_CACHE",
            "minimum_age_days": 7,
            "priority": 10,
        },
    )
    assert created.status_code == 201

    matched = client.get(
        "/api/v1/projects/project-a/storage/lifecycle-policies",
        headers=headers,
        params={"q": "preview", "state": "DRAFT", "object_role": "REBUILDABLE_DERIVATIVE"},
    )
    assert matched.status_code == 200
    assert len(matched.json()["items"]) == 1

    unmatched = client.get(
        "/api/v1/projects/project-a/storage/lifecycle-policies",
        headers=headers,
        params={"state": "ENABLED"},
    )
    assert unmatched.status_code == 200
    assert unmatched.json()["items"] == []


def test_cache_cleanup_routes_enforce_capabilities_and_headers() -> None:
    service = StorageGovernanceService(
        InMemoryStorageRepository(), cursor_secret="router-cleanup-test"
    )
    read_only_auth = AuthContext(
        subject_id="storage-reader",
        organization_ids=frozenset({"organization-a"}),
        project_ids=frozenset({"project-a"}),
        region_codes=frozenset({"global"}),
        capabilities=frozenset({"storage.lifecycle.read"}),
        scope_pairs=frozenset({("project-a", "global")}),
        organization_scope_triples=frozenset({("organization-a", "project-a", "global")}),
        organization_scoped_capabilities=frozenset(
            {("organization-a", "project-a", "storage.lifecycle.read")}
        ),
    )
    headers = {
        "X-Organization-Id": "organization-a",
        "X-Project-Id": "project-a",
        "X-Region-Code": "global",
    }

    app_read = app_with_auth(read_only_auth)
    app_read.dependency_overrides[get_storage_governance_service] = lambda: service
    client_read = TestClient(app_read)

    preview = client_read.get(
        "/api/v1/projects/project-a/storage/cache-cleanup/preview",
        headers=headers,
    )
    assert preview.status_code == 200
    assert preview.headers["cache-control"] == "private, no-store"
    assert len(preview.json()["categories"]) == 5

    denied_run = client_read.post(
        "/api/v1/projects/project-a/storage/cache-cleanup:run",
        headers=headers,
    )
    assert denied_run.status_code == 403
    assert denied_run.json()["code"] == "CAPABILITY_REQUIRED"

    manage_auth = AuthContext(
        subject_id="storage-manager",
        organization_ids=frozenset({"organization-a"}),
        project_ids=frozenset({"project-a"}),
        region_codes=frozenset({"global"}),
        capabilities=frozenset({"storage.lifecycle.read", "storage.lifecycle.manage"}),
        scope_pairs=frozenset({("project-a", "global")}),
        organization_scope_triples=frozenset({("organization-a", "project-a", "global")}),
        organization_scoped_capabilities=frozenset(
            {
                ("organization-a", "project-a", "storage.lifecycle.read"),
                ("organization-a", "project-a", "storage.lifecycle.manage"),
            }
        ),
    )
    app_manage = app_with_auth(manage_auth)
    app_manage.dependency_overrides[get_storage_governance_service] = lambda: service
    run_resp = TestClient(app_manage).post(
        "/api/v1/projects/project-a/storage/cache-cleanup:run",
        headers=headers,
    )
    assert run_resp.status_code == 200
    assert run_resp.headers["cache-control"] == "private, no-store"
    assert run_resp.json()["project_id"] == "project-a"
