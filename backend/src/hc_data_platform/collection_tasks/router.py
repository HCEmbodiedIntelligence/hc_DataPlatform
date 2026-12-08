from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Response

from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.http import VerifiedAuth, authorize_scope

from .captures import CaptureProgressPage
from .deletion import TaskDeletionResult
from .models import (
    BatchCollectionTaskProgressRequest,
    BatchCollectionTaskProgressResponse,
    CollectionTask,
    CollectionTaskPackageList,
    CollectionTaskPage,
    CollectionTaskProgress,
    CollectionTaskStatus,
    CreateCollectionTask,
    Identifier,
    UpdateCollectionTask,
)
from .service import CollectionTaskService, CommandResult

router = APIRouter(prefix="/api/v1", tags=["collection-tasks"])

_service = CollectionTaskService()


def configure_collection_tasks(service: CollectionTaskService) -> None:
    global _service
    _service = service


def get_collection_task_service() -> CollectionTaskService:
    return _service


Service = Annotated[CollectionTaskService, Depends(get_collection_task_service)]
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)]
IfMatch = Annotated[str, Header(alias="If-Match", min_length=1, max_length=128)]
RegionCode = Annotated[
    str,
    Header(alias="X-Region-Code", min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$"),
]
OrganizationId = Annotated[
    str,
    Header(
        alias="X-Organization-Id",
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9._-]+$",
    ),
]
OptionalRegionCode = Annotated[
    str | None,
    Header(alias="X-Region-Code", min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$"),
]


def _authorize_read(auth: AuthContext, organization_id: str, project_id: str) -> None:
    authorize_scope(auth, project_id, "collection_task.read", organization_id=organization_id)


def _authorize_manage(auth: AuthContext, organization_id: str, project_id: str) -> None:
    authorize_scope(auth, project_id, "collection_task.manage", organization_id=organization_id)


def _command_headers(
    response: Response,
    service: CollectionTaskService,
    result: CommandResult,
) -> None:
    response.headers["ETag"] = service.etag(result.record)
    response.headers["Idempotency-Replayed"] = "true" if result.replayed else "false"


def _no_store(response: Response) -> None:
    """Collection-task definitions and progress are tenant-scoped operational facts."""

    response.headers["Cache-Control"] = "no-store"


@router.delete(
    "/projects/{project_id}/collection-tasks/{collection_task_id}",
    response_model=TaskDeletionResult,
    operation_id="deleteCollectionTask",
)
def delete_collection_task(
    project_id: Identifier,
    collection_task_id: Identifier,
    response: Response,
    auth: VerifiedAuth,
    service: Service,
    organization_id: OrganizationId,
    region_code: RegionCode,
    if_match: IfMatch,
    idempotency_key: IdempotencyKey,
) -> TaskDeletionResult:
    authorize_scope(
        auth,
        project_id,
        auth.resource_action(
            "collection_task.delete",
            (collection_task_id,),
            project_id,
            organization_id,
        ),
        organization_id=organization_id,
        region_code=region_code,
    )
    if service.deletion is None:
        from hc_data_platform.core.errors import problem

        raise problem(
            status=503,
            code="TASK_DELETE_UNAVAILABLE",
            title="Deletion unavailable",
            detail="任务删除服务尚未配置。",
        )
    result = service.deletion.delete(
        (organization_id, project_id, region_code), collection_task_id, if_match, idempotency_key
    )
    _no_store(response)
    return result


@router.post(
    "/projects/{project_id}/collection-tasks",
    response_model=CollectionTask,
    status_code=201,
    operation_id="createCollectionTask",
)
def create_collection_task(
    project_id: Identifier,
    command: CreateCollectionTask,
    response: Response,
    service: Service,
    auth: VerifiedAuth,
    organization_id: OrganizationId,
    idempotency_key: IdempotencyKey,
    region_code: OptionalRegionCode = None,
) -> CollectionTask:
    authorize_scope(auth, project_id, "collection_task.manage", region_code, organization_id)
    if command.capture_plan is not None and region_code is None:
        from hc_data_platform.core.errors import problem

        raise problem(
            status=422,
            code="CAPTURE_REGION_REQUIRED",
            title="请选择任务采集区域",
            detail="创建带采集方案的任务需要 X-Region-Code，以固定任务与数据集的区域。",
        )
    _no_store(response)
    result = service.create(
        organization_id=organization_id,
        project_id=project_id,
        command=command,
        idempotency_key=idempotency_key,
        created_by=auth.subject_id,
    )
    _command_headers(response, service, result)
    response.headers["Location"] = (
        f"/api/v1/projects/{project_id}/collection-tasks/{result.record.collection_task_id}"
    )
    return result.record.public()


@router.get(
    "/projects/{project_id}/collection-tasks",
    response_model=CollectionTaskPage,
    operation_id="listCollectionTasks",
)
def list_collection_tasks(
    project_id: Identifier,
    response: Response,
    service: Service,
    auth: VerifiedAuth,
    organization_id: OrganizationId,
    status: Annotated[CollectionTaskStatus | None, Query()] = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    notes: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=16_384)] = None,
) -> CollectionTaskPage:
    _authorize_read(auth, organization_id, project_id)
    _no_store(response)
    return service.list(
        organization_id=organization_id,
        project_id=project_id,
        status=status,
        q=q,
        notes=notes,
        limit=limit,
        cursor=cursor,
    )


@router.get(
    "/projects/{project_id}/collection-tasks/{collection_task_id}",
    response_model=CollectionTask,
    operation_id="getCollectionTask",
)
def get_collection_task(
    project_id: Identifier,
    collection_task_id: Identifier,
    response: Response,
    service: Service,
    auth: VerifiedAuth,
    organization_id: OrganizationId,
) -> CollectionTask:
    _authorize_read(auth, organization_id, project_id)
    _no_store(response)
    record = service.detail(organization_id, project_id, collection_task_id)
    response.headers["ETag"] = service.etag(record)
    return record.public()


@router.patch(
    "/projects/{project_id}/collection-tasks/{collection_task_id}",
    response_model=CollectionTask,
    operation_id="updateCollectionTask",
)
def update_collection_task(
    project_id: Identifier,
    collection_task_id: Identifier,
    command: UpdateCollectionTask,
    response: Response,
    service: Service,
    auth: VerifiedAuth,
    organization_id: OrganizationId,
    if_match: IfMatch,
) -> CollectionTask:
    _authorize_manage(auth, organization_id, project_id)
    _no_store(response)
    record = service.update(
        organization_id=organization_id,
        project_id=project_id,
        collection_task_id=collection_task_id,
        command=command,
        if_match=if_match,
    )
    response.headers["ETag"] = service.etag(record)
    return record.public()


@router.post(
    "/projects/{project_id}/collection-tasks/{collection_task_id}:close",
    response_model=CollectionTask,
    operation_id="closeCollectionTask",
)
def close_collection_task(
    project_id: Identifier,
    collection_task_id: Identifier,
    response: Response,
    service: Service,
    auth: VerifiedAuth,
    organization_id: OrganizationId,
    if_match: IfMatch,
    idempotency_key: IdempotencyKey,
) -> CollectionTask:
    _authorize_manage(auth, organization_id, project_id)
    _no_store(response)
    result = service.close(
        organization_id=organization_id,
        project_id=project_id,
        collection_task_id=collection_task_id,
        if_match=if_match,
        idempotency_key=idempotency_key,
    )
    _command_headers(response, service, result)
    return result.record.public()


@router.post(
    "/projects/{project_id}/collection-tasks/{collection_task_id}:cancel",
    response_model=CollectionTask,
    operation_id="cancelCollectionTask",
)
def cancel_collection_task(
    project_id: Identifier,
    collection_task_id: Identifier,
    response: Response,
    service: Service,
    auth: VerifiedAuth,
    organization_id: OrganizationId,
    if_match: IfMatch,
    idempotency_key: IdempotencyKey,
) -> CollectionTask:
    _authorize_manage(auth, organization_id, project_id)
    _no_store(response)
    result = service.cancel(
        organization_id=organization_id,
        project_id=project_id,
        collection_task_id=collection_task_id,
        if_match=if_match,
        idempotency_key=idempotency_key,
    )
    _command_headers(response, service, result)
    return result.record.public()


@router.post(
    "/projects/{project_id}/collection-tasks/{collection_task_id}:reopen",
    response_model=CollectionTask,
    operation_id="reopenCollectionTask",
)
def reopen_collection_task(
    project_id: Identifier,
    collection_task_id: Identifier,
    response: Response,
    service: Service,
    auth: VerifiedAuth,
    organization_id: OrganizationId,
    if_match: IfMatch,
    idempotency_key: IdempotencyKey,
) -> CollectionTask:
    _authorize_manage(auth, organization_id, project_id)
    _no_store(response)
    result = service.reopen(
        organization_id=organization_id,
        project_id=project_id,
        collection_task_id=collection_task_id,
        if_match=if_match,
        idempotency_key=idempotency_key,
    )
    _command_headers(response, service, result)
    return result.record.public()


@router.get(
    "/projects/{project_id}/collection-tasks/{collection_task_id}/progress",
    response_model=CollectionTaskProgress,
    operation_id="getCollectionTaskProgress",
)
def get_collection_task_progress(
    project_id: Identifier,
    collection_task_id: Identifier,
    region_code: RegionCode,
    response: Response,
    service: Service,
    auth: VerifiedAuth,
    organization_id: OrganizationId,
) -> CollectionTaskProgress:
    authorize_scope(
        auth,
        project_id,
        "collection_task.read",
        region_code,
        organization_id=organization_id,
    )
    _no_store(response)
    return service.progress(organization_id, project_id, collection_task_id, region_code)


@router.post(
    "/projects/{project_id}/regions/{region_code}/collection-tasks:batch-progress",
    response_model=BatchCollectionTaskProgressResponse,
    operation_id="batchGetCollectionTaskProgress",
)
def batch_get_collection_task_progress(
    project_id: Identifier,
    region_code: Identifier,
    command: BatchCollectionTaskProgressRequest,
    response: Response,
    service: Service,
    auth: VerifiedAuth,
    organization_id: OrganizationId,
) -> BatchCollectionTaskProgressResponse:
    authorize_scope(
        auth,
        project_id,
        "collection_task.read",
        region_code,
        organization_id=organization_id,
    )
    _no_store(response)
    return service.batch_progress(
        organization_id,
        project_id,
        command.collection_task_ids,
        region_code,
    )


@router.get(
    "/projects/{project_id}/collection-tasks/{collection_task_id}/packages",
    response_model=CollectionTaskPackageList,
    operation_id="listCollectionTaskPackages",
)
def list_collection_task_packages(
    project_id: Identifier,
    collection_task_id: Identifier,
    region_code: RegionCode,
    response: Response,
    service: Service,
    auth: VerifiedAuth,
    organization_id: OrganizationId,
) -> CollectionTaskPackageList:
    authorize_scope(
        auth,
        project_id,
        "collection_task.read",
        region_code,
        organization_id=organization_id,
    )
    _no_store(response)
    return service.packages(organization_id, project_id, collection_task_id, region_code)


@router.get(
    "/projects/{project_id}/capture-progress",
    response_model=CaptureProgressPage,
    operation_id="listCaptureProgress",
)
def list_capture_progress(
    project_id: Identifier,
    region_code: RegionCode,
    response: Response,
    service: Service,
    auth: VerifiedAuth,
    organization_id: OrganizationId,
    collection_task_id: Annotated[str | None, Query(max_length=128)] = None,
    robot_id: Annotated[str | None, Query(max_length=128)] = None,
    dataset_id: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
    unfinished_uploads_only: bool = False,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> CaptureProgressPage:
    authorize_scope(
        auth,
        project_id,
        "collection_task.read",
        region_code,
        organization_id=organization_id,
    )
    _no_store(response)
    return service.captures(
        organization_id,
        project_id,
        region_code,
        collection_task_id,
        limit=limit,
        offset=offset,
        robot_id=robot_id,
        dataset_id=dataset_id,
        unfinished_uploads_only=unfinished_uploads_only,
    )
