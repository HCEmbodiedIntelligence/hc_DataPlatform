from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, Response

from hc_data_platform.core.context import current_request_context, select_request_scope
from hc_data_platform.security.http import VerifiedAuth
from hc_data_platform.security.scope import ScopeGuard

from .models import (
    CacheCleanupPreview,
    CacheCleanupRunResponse,
    CapacityHistory,
    CapacityInventoryPage,
    CapacityPortfolio,
    CapacitySnapshot,
    CreateLifecyclePolicy,
    DeletePersistentExportResponse,
    LifecycleAuditPage,
    LifecyclePolicy,
    LifecyclePolicyPage,
    LifecyclePolicyState,
    ObjectRole,
    PersistentExportList,
    UpdateLifecyclePolicy,
)
from .service import StorageGovernanceService
from .task_usage_models import ProjectTaskStorage, TaskStorageFilePage, UsageCategory

router = APIRouter(prefix="/api/v1/projects/{project_id}/storage", tags=["storage"])

_service = StorageGovernanceService.in_memory()


def configure_storage_governance(service: StorageGovernanceService) -> None:
    global _service
    _service = service


def get_storage_governance_service() -> StorageGovernanceService:
    return _service


ServiceDependency = Annotated[
    StorageGovernanceService,
    Depends(get_storage_governance_service),
]
IdempotencyKey = Annotated[
    str,
    Header(alias="Idempotency-Key", min_length=1, max_length=256),
]
IfMatch = Annotated[str, Header(alias="If-Match", min_length=1, max_length=256)]
Cursor = Annotated[str | None, Query(max_length=16384)]
Limit = Annotated[int, Query(ge=1, le=100)]
HistoryStart = Annotated[datetime | None, Query(alias="from")]
HistoryEnd = Annotated[datetime | None, Query(alias="to")]


def _request_id(request: Request) -> str:
    value = getattr(request.state, "request_id", None)
    return value if isinstance(value, str) and value else "request-id-unavailable"


def _mutation_headers(response: Response, *, etag: str | None, replayed: bool) -> None:
    if etag is not None:
        response.headers["ETag"] = etag
    response.headers["Idempotency-Replayed"] = "true" if replayed else "false"
    response.headers["Cache-Control"] = "no-store"


def _select_project_scope(auth: VerifiedAuth, project_id: str) -> None:
    """Bind DB RLS to the verified path scope, never a caller-supplied header."""

    request_scope = current_request_context()
    ScopeGuard.require(
        auth,
        project_id,
        request_scope.region_code,
        request_scope.organization_id,
    )
    select_request_scope(
        project_id,
        request_scope.region_code,
        organization_id=request_scope.organization_id,
    )


def _read_headers(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


@router.get("/task-usage", response_model=ProjectTaskStorage, operation_id="getTaskStorageUsage")
def get_task_storage_usage(
    project_id: str,
    response: Response,
    auth: VerifiedAuth,
    service: ServiceDependency,
    refresh: bool = False,
) -> ProjectTaskStorage:
    _select_project_scope(auth, project_id)
    _read_headers(response)
    return service.task_storage_overview(project_id=project_id, actor=auth, refresh=refresh)


@router.get(
    "/task-usage/files", response_model=TaskStorageFilePage, operation_id="listTaskStorageFiles"
)
def list_task_storage_files(
    project_id: str,
    response: Response,
    auth: VerifiedAuth,
    service: ServiceDependency,
    group_id: str,
    category: UsageCategory | None = None,
    search: str = "",
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> TaskStorageFilePage:
    _select_project_scope(auth, project_id)
    _read_headers(response)
    return service.task_storage_files(
        project_id=project_id,
        actor=auth,
        group_id=group_id,
        category=category,
        search=search,
        offset=offset,
        limit=limit,
    )


@router.get(
    "/persistent-exports",
    response_model=PersistentExportList,
    operation_id="listPersistentExports",
)
def list_persistent_exports(
    project_id: str,
    response: Response,
    auth: VerifiedAuth,
    service: ServiceDependency,
) -> PersistentExportList:
    _select_project_scope(auth, project_id)
    _read_headers(response)
    return service.list_persistent_exports(project_id=project_id, actor=auth)


@router.delete(
    "/persistent-exports",
    response_model=DeletePersistentExportResponse,
    operation_id="deletePersistentExport",
)
def delete_persistent_export(
    project_id: str,
    object_key: Annotated[str, Query(min_length=1, max_length=2048)],
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    service: ServiceDependency,
) -> DeletePersistentExportResponse:
    _select_project_scope(auth, project_id)
    _read_headers(response)
    return service.delete_persistent_export(
        project_id=project_id,
        object_key=object_key,
        actor=auth,
        request_id=_request_id(request),
    )


@router.get(
    "/capacity",
    response_model=CapacitySnapshot,
    operation_id="getStorageCapacity",
)
def get_capacity_snapshot(
    project_id: str,
    response: Response,
    auth: VerifiedAuth,
    service: ServiceDependency,
) -> CapacitySnapshot:
    _select_project_scope(auth, project_id)
    _read_headers(response)
    return service.capacity_snapshot(project_id=project_id, actor=auth)


@router.get(
    "/capacity/history",
    response_model=CapacityHistory,
    operation_id="getStorageCapacityHistory",
)
def get_capacity_history(
    project_id: str,
    response: Response,
    auth: VerifiedAuth,
    service: ServiceDependency,
    from_at: HistoryStart = None,
    to_at: HistoryEnd = None,
) -> CapacityHistory:
    _select_project_scope(auth, project_id)
    _read_headers(response)
    return service.capacity_history(
        project_id=project_id,
        actor=auth,
        window_start=from_at,
        window_end=to_at,
    )


@router.get(
    "/capacity/portfolio",
    response_model=CapacityPortfolio,
    operation_id="getStorageCapacityPortfolio",
)
def get_capacity_portfolio(
    project_id: str,
    project_ids: Annotated[list[str], Query(min_length=1, max_length=100)],
    response: Response,
    auth: VerifiedAuth,
    service: ServiceDependency,
) -> CapacityPortfolio:
    _select_project_scope(auth, project_id)
    _read_headers(response)
    return service.capacity_portfolio(project_ids=project_ids, actor=auth)


@router.get(
    "/inventory",
    response_model=CapacityInventoryPage,
    operation_id="listStorageInventory",
)
def list_capacity_inventory(
    project_id: str,
    response: Response,
    auth: VerifiedAuth,
    service: ServiceDependency,
    snapshot_id: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
    cursor: Cursor = None,
    limit: Limit = 50,
) -> CapacityInventoryPage:
    _select_project_scope(auth, project_id)
    _read_headers(response)
    return service.inventory_page(
        project_id=project_id,
        actor=auth,
        snapshot_id=snapshot_id,
        cursor=cursor,
        limit=limit,
    )


@router.get(
    "/lifecycle-policies",
    response_model=LifecyclePolicyPage,
    operation_id="listLifecyclePolicies",
)
def list_lifecycle_policies(
    project_id: str,
    response: Response,
    auth: VerifiedAuth,
    service: ServiceDependency,
    cursor: Cursor = None,
    limit: Limit = 50,
    q: Annotated[str | None, Query(max_length=256)] = None,
    state: Annotated[LifecyclePolicyState | None, Query()] = None,
    object_role: Annotated[ObjectRole | None, Query()] = None,
) -> LifecyclePolicyPage:
    _select_project_scope(auth, project_id)
    _read_headers(response)
    return service.list_policies(
        project_id=project_id,
        actor=auth,
        cursor=cursor,
        limit=limit,
        q=q,
        state=state,
        object_role=object_role,
    )


@router.post(
    "/lifecycle-policies",
    response_model=LifecyclePolicy,
    status_code=201,
    operation_id="createLifecyclePolicy",
)
def create_lifecycle_policy(
    project_id: str,
    command: CreateLifecyclePolicy,
    request: Request,
    response: Response,
    idempotency_key: IdempotencyKey,
    auth: VerifiedAuth,
    service: ServiceDependency,
) -> LifecyclePolicy:
    _select_project_scope(auth, project_id)
    outcome = service.create_policy(
        project_id=project_id,
        command=command,
        actor=auth,
        idempotency_key=idempotency_key,
        request_id=_request_id(request),
    )
    assert outcome.policy is not None
    _mutation_headers(response, etag=outcome.policy.etag, replayed=outcome.replayed)
    return outcome.policy


@router.get(
    "/lifecycle-policies/{policy_id}",
    response_model=LifecyclePolicy,
    operation_id="getLifecyclePolicy",
)
def get_lifecycle_policy(
    project_id: str,
    policy_id: str,
    response: Response,
    auth: VerifiedAuth,
    service: ServiceDependency,
) -> LifecyclePolicy:
    _select_project_scope(auth, project_id)
    _read_headers(response)
    policy = service.get_policy(project_id=project_id, policy_id=policy_id, actor=auth)
    response.headers["ETag"] = policy.etag
    return policy


@router.put(
    "/lifecycle-policies/{policy_id}",
    response_model=LifecyclePolicy,
    operation_id="updateLifecyclePolicy",
)
def update_lifecycle_policy(
    project_id: str,
    policy_id: str,
    command: UpdateLifecyclePolicy,
    request: Request,
    response: Response,
    if_match: IfMatch,
    idempotency_key: IdempotencyKey,
    auth: VerifiedAuth,
    service: ServiceDependency,
) -> LifecyclePolicy:
    _select_project_scope(auth, project_id)
    outcome = service.update_policy(
        project_id=project_id,
        policy_id=policy_id,
        command=command,
        actor=auth,
        if_match=if_match,
        idempotency_key=idempotency_key,
        request_id=_request_id(request),
    )
    assert outcome.policy is not None
    _mutation_headers(response, etag=outcome.policy.etag, replayed=outcome.replayed)
    return outcome.policy


@router.post(
    "/lifecycle-policies/{policy_id}/enable",
    response_model=LifecyclePolicy,
    operation_id="enableLifecyclePolicy",
)
def enable_lifecycle_policy(
    project_id: str,
    policy_id: str,
    request: Request,
    response: Response,
    if_match: IfMatch,
    idempotency_key: IdempotencyKey,
    auth: VerifiedAuth,
    service: ServiceDependency,
) -> LifecyclePolicy:
    _select_project_scope(auth, project_id)
    outcome = service.enable_policy(
        project_id=project_id,
        policy_id=policy_id,
        actor=auth,
        if_match=if_match,
        idempotency_key=idempotency_key,
        request_id=_request_id(request),
    )
    assert outcome.policy is not None
    _mutation_headers(response, etag=outcome.policy.etag, replayed=outcome.replayed)
    return outcome.policy


@router.post(
    "/lifecycle-policies/{policy_id}/pause",
    response_model=LifecyclePolicy,
    operation_id="pauseLifecyclePolicy",
)
def pause_lifecycle_policy(
    project_id: str,
    policy_id: str,
    request: Request,
    response: Response,
    if_match: IfMatch,
    idempotency_key: IdempotencyKey,
    auth: VerifiedAuth,
    service: ServiceDependency,
) -> LifecyclePolicy:
    _select_project_scope(auth, project_id)
    outcome = service.pause_policy(
        project_id=project_id,
        policy_id=policy_id,
        actor=auth,
        if_match=if_match,
        idempotency_key=idempotency_key,
        request_id=_request_id(request),
    )
    assert outcome.policy is not None
    _mutation_headers(response, etag=outcome.policy.etag, replayed=outcome.replayed)
    return outcome.policy


@router.delete(
    "/lifecycle-policies/{policy_id}",
    status_code=204,
    operation_id="deleteLifecyclePolicy",
)
def delete_lifecycle_policy(
    project_id: str,
    policy_id: str,
    request: Request,
    response: Response,
    if_match: IfMatch,
    idempotency_key: IdempotencyKey,
    auth: VerifiedAuth,
    service: ServiceDependency,
) -> None:
    _select_project_scope(auth, project_id)
    outcome = service.delete_policy(
        project_id=project_id,
        policy_id=policy_id,
        actor=auth,
        if_match=if_match,
        idempotency_key=idempotency_key,
        request_id=_request_id(request),
    )
    _mutation_headers(response, etag=None, replayed=outcome.replayed)


@router.get(
    "/lifecycle-audit",
    response_model=LifecycleAuditPage,
    operation_id="listLifecycleAudit",
)
def list_lifecycle_audit(
    project_id: str,
    response: Response,
    auth: VerifiedAuth,
    service: ServiceDependency,
    cursor: Cursor = None,
    limit: Limit = 50,
) -> LifecycleAuditPage:
    _select_project_scope(auth, project_id)
    _read_headers(response)
    return service.list_audit(
        project_id=project_id,
        actor=auth,
        cursor=cursor,
        limit=limit,
    )


@router.get(
    "/cache-cleanup/preview",
    response_model=CacheCleanupPreview,
    operation_id="previewStorageCacheCleanup",
)
def preview_cache_cleanup(
    project_id: str,
    response: Response,
    auth: VerifiedAuth,
    service: ServiceDependency,
) -> CacheCleanupPreview:
    _select_project_scope(auth, project_id)
    _read_headers(response)
    return service.preview_cache_cleanup(project_id=project_id, actor=auth)


@router.post(
    "/cache-cleanup:run",
    response_model=CacheCleanupRunResponse,
    operation_id="runStorageCacheCleanup",
)
def run_cache_cleanup(
    project_id: str,
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    service: ServiceDependency,
) -> CacheCleanupRunResponse:
    _select_project_scope(auth, project_id)
    _read_headers(response)
    return service.run_cache_cleanup(
        project_id=project_id,
        actor=auth,
        request_id=_request_id(request),
    )
