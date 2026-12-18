"""Revision file, delivery, and logical snapshot endpoints for annotation."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, Response

from hc_data_platform.core.errors import problem
from hc_data_platform.integrations.annotation_logical import AnnotationLogicalService
from hc_data_platform.logical_data.models import AnnotationLogicalSnapshot
from hc_data_platform.security.http import VerifiedAuth, authorize_scope

from ..delivery_models import (
    AnnotationDeliveryDownload,
    AnnotationDeliveryJob,
    DeliveryGeneration,
    RequestAnnotationDelivery,
)
from ..revision_files import AnnotationRevisionFile
from .router_state import (
    _DELIVERY_ERRORS,
    _FILE_ERRORS,
    AuthDependency,
    DeliveryDependency,
    IdempotencyKey,
    RequestRevisionFile,
    RevisionFileDependency,
    RevisionQuery,
)

delivery_router = APIRouter(tags=["annotation"])
logical_router = APIRouter(tags=["logical_data"])


@delivery_router.post(
    "/annotation-tasks/{task_id}/deliveries",
    response_model=AnnotationDeliveryJob,
    responses=_DELIVERY_ERRORS,
)
def request_annotation_delivery(
    task_id: str,
    body: RequestAnnotationDelivery,
    auth: AuthDependency,
    service: DeliveryDependency,
    response: Response,
    idempotency_key: IdempotencyKey,
):
    """Queue one complete RGB-D package with an explicit subtask track.

    Defaults to the currently approved immutable revision. A draft requires both
    revision and allow_unreviewed=true. Media is byte-copied, without requantizing.
    Reusing an idempotency key returns the original frozen selection.
    """
    response.headers["Cache-Control"] = "no-store"
    return service.request(task_id, body, idempotency_key, auth)


@delivery_router.get(
    "/annotation-tasks/{task_id}/deliveries",
    response_model=list[AnnotationDeliveryJob],
    responses=_DELIVERY_ERRORS,
)
def list_annotation_deliveries(
    task_id: str,
    auth: AuthDependency,
    service: DeliveryDependency,
    response: Response,
    limit: int = Query(25, ge=1, le=100),
    before: str | None = Query(None, pattern=r"^ad_[0-9a-f]{64}$"),
):
    """Read persisted jobs, newest first. Pass the last job_id as before for the next page."""
    response.headers["Cache-Control"] = "no-store"
    return service.list(task_id, auth, limit=limit, before=before)


@delivery_router.get(
    "/annotation-tasks/{task_id}/deliveries/{job_id}",
    response_model=AnnotationDeliveryJob,
    responses=_DELIVERY_ERRORS,
)
def get_annotation_delivery(
    task_id: str, job_id: str, auth: AuthDependency, service: DeliveryDependency, response: Response
):
    response.headers["Cache-Control"] = "no-store"
    return service.status(task_id, job_id, auth)


@delivery_router.post(
    "/annotation-tasks/{task_id}/deliveries/{job_id}/cancel",
    response_model=AnnotationDeliveryJob,
    responses=_DELIVERY_ERRORS,
)
def cancel_annotation_delivery(
    task_id: str,
    job_id: str,
    body: DeliveryGeneration,
    auth: AuthDependency,
    service: DeliveryDependency,
    response: Response,
):
    """Fence the active worker immediately. Existing source/artifact objects are retained."""
    response.headers["Cache-Control"] = "no-store"
    return service.command(task_id, job_id, body.expected_generation, auth, retry=False)


@delivery_router.post(
    "/annotation-tasks/{task_id}/deliveries/{job_id}/retry",
    response_model=AnnotationDeliveryJob,
    responses=_DELIVERY_ERRORS,
)
def retry_annotation_delivery(
    task_id: str,
    job_id: str,
    body: DeliveryGeneration,
    auth: AuthDependency,
    service: DeliveryDependency,
    response: Response,
):
    """Retry the same frozen data/revision/track. Never creates an annotation revision."""
    response.headers["Cache-Control"] = "no-store"
    return service.command(task_id, job_id, body.expected_generation, auth, retry=True)


@delivery_router.post(
    "/annotation-tasks/{task_id}/deliveries/{job_id}/download",
    response_model=AnnotationDeliveryDownload,
    responses=_DELIVERY_ERRORS,
)
def download_annotation_delivery(
    task_id: str, job_id: str, auth: AuthDependency, service: DeliveryDependency, response: Response
):
    """Reauthorize task ownership and verify the cached archive before issuing a 5-minute grant."""
    response.headers["Cache-Control"] = "no-store"
    return service.download(task_id, job_id, auth)


@delivery_router.get(
    "/annotation-tasks/{task_id}/revisions/{revision}/file",
    response_model=AnnotationRevisionFile,
    responses=_FILE_ERRORS,
)
def revision_file_status(
    task_id: str,
    revision: int,
    auth: AuthDependency,
    service: RevisionFileDependency,
    response: Response,
):
    """Read generation state for one saved revision without creating a job or file."""
    response.headers["Cache-Control"] = "no-store"
    return service.status(task_id, revision, auth)


@delivery_router.post(
    "/annotation-tasks/{task_id}/revisions/{revision}/file",
    response_model=AnnotationRevisionFile,
    responses=_FILE_ERRORS,
)
def request_revision_file(
    task_id: str,
    revision: int,
    body: RequestRevisionFile,
    auth: AuthDependency,
    service: RevisionFileDependency,
    response: Response,
):
    """Request generation/retry using the observed generation; never create a new revision."""
    response.headers["Cache-Control"] = "no-store"
    return service.request(task_id, revision, body.expected_generation, auth)


@delivery_router.get(
    "/annotation-tasks/{task_id}/annotation-file/current",
    response_class=Response,
    responses={
        **_FILE_ERRORS,
        200: {"content": {"application/json": {"schema": {"type": "object"}}}},
    },
)
def download_current_annotation_file(
    task_id: str, auth: AuthDependency, service: RevisionFileDependency
):
    """Read the latest saved annotation.json, including unreviewed drafts."""
    download = service.download(task_id, auth, current=True, allow_unreviewed=True)
    return _annotation_file_response(download, current=True)


@delivery_router.get(
    "/annotation-tasks/{task_id}/annotation-file",
    response_class=Response,
    responses={
        **_FILE_ERRORS,
        200: {"content": {"application/json": {"schema": {"type": "object"}}}},
    },
)
def download_revision_file(
    task_id: str,
    auth: AuthDependency,
    service: RevisionFileDependency,
    revision: RevisionQuery = None,
    allow_unreviewed: bool = False,
):
    """Download exact hc-annotation/1 bytes. Defaults to the current approved revision.

    Unreviewed downloads require both an explicit revision and allow_unreviewed=true.
    The immutable file contains data_binding, revision (all Tags/attributes/objects/relations),
    complete tag_schema, half-open step conventions, cumulative operations and source facts.
    Later review records never rewrite these bytes. Response headers identify revision,
    current approval/submission (when applicable), and the verified content SHA-256.
    """
    download = service.download(task_id, auth, revision=revision, allow_unreviewed=allow_unreviewed)
    return _annotation_file_response(download, current=False)


def _annotation_file_response(download, *, current):
    label = "approved" if download.approved else "unreviewed"
    filename = (
        "annotation.json" if current else f"annotation-r{download.file.revision}-{label}.json"
    )
    headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'attachment; filename="{filename}"',
        "X-Annotation-Revision": str(download.file.revision),
        "X-Annotation-Review-Status": label,
        "X-Content-SHA256": download.file.content_sha256,
    }
    if download.review_id:
        headers["X-Annotation-Review-ID"] = download.review_id
        headers["X-Annotation-Submission-ID"] = download.submission_id
    return Response(download.content, media_type="application/json", headers=headers)


def application_service(request: Request) -> AnnotationLogicalService:
    service = getattr(request.app.state, "annotation_logical", None)
    if not isinstance(service, AnnotationLogicalService):
        raise problem(
            status=503,
            code="ANNOTATION_LOGICAL_UNAVAILABLE",
            title="Annotation logical source unavailable",
            detail="The application task-to-logical reader is not configured.",
        )
    return service


@logical_router.get(
    "/projects/{project_id}/regions/{region_code}/annotation-tasks/{task_id}/logical",
    operation_id="getAnnotationLogicalDataSnapshot",
    response_model=AnnotationLogicalSnapshot,
)
def logical_snapshot(
    project_id: str,
    region_code: str,
    task_id: str,
    auth: VerifiedAuth,
    organization_id: Annotated[
        str, Header(alias="X-Organization-Id", min_length=1, max_length=128)
    ],
    service: Annotated[AnnotationLogicalService, Depends(application_service)],
    response: Response,
    include_model: bool = False,
) -> AnnotationLogicalSnapshot:
    authorize_scope(auth, project_id, "annotation_task.read", region_code, organization_id)
    response.headers["Cache-Control"] = "no-store"
    try:
        return service.snapshot(
            task_id,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            auth=auth,
            include_model=include_model,
        )
    except KeyError as exc:
        raise problem(
            status=404,
            code="ANNOTATION_LOGICAL_NOT_FOUND",
            title="Annotation logical source unavailable",
            detail="The fixed annotation source is unavailable.",
        ) from exc
