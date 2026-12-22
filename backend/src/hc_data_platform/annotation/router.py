"""FastAPI boundary for scoped annotation, revision, and review workflows."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Request, Response

from hc_data_platform.core.errors import problem
from hc_data_platform.ingest.models import ManifestDiscoveryV1

from .auto_jobs import (
    AutoAnnotationJob,
)
from .internal import router_state as _router_state
from .internal.delivery_routes import (
    _annotation_file_response as _annotation_file_response,
)
from .internal.delivery_routes import (
    application_service as application_service,
)
from .internal.delivery_routes import (
    cancel_annotation_delivery as cancel_annotation_delivery,
)
from .internal.delivery_routes import (
    delivery_router,
)
from .internal.delivery_routes import (
    download_annotation_delivery as download_annotation_delivery,
)
from .internal.delivery_routes import (
    download_current_annotation_file as download_current_annotation_file,
)
from .internal.delivery_routes import (
    download_revision_file as download_revision_file,
)
from .internal.delivery_routes import (
    get_annotation_delivery as get_annotation_delivery,
)
from .internal.delivery_routes import (
    list_annotation_deliveries as list_annotation_deliveries,
)
from .internal.delivery_routes import (
    logical_router as logical_router,
)
from .internal.delivery_routes import (
    logical_snapshot as logical_snapshot,
)
from .internal.delivery_routes import (
    request_annotation_delivery as request_annotation_delivery,
)
from .internal.delivery_routes import (
    request_revision_file as request_revision_file,
)
from .internal.delivery_routes import (
    retry_annotation_delivery as retry_annotation_delivery,
)
from .internal.delivery_routes import (
    revision_file_status as revision_file_status,
)
from .internal.router_state import (
    _DELIVERY_ERRORS as _DELIVERY_ERRORS,
)
from .internal.router_state import (
    _FILE_ERRORS as _FILE_ERRORS,
)
from .internal.router_state import (
    ApplyAutoAnnotationRequest as ApplyAutoAnnotationRequest,
)
from .internal.router_state import (
    AuthDependency as AuthDependency,
)
from .internal.router_state import (
    AutoAnnotationRequest as AutoAnnotationRequest,
)
from .internal.router_state import (
    AutoJobDependency as AutoJobDependency,
)
from .internal.router_state import (
    CreateTagSchemaVersionRequest as CreateTagSchemaVersionRequest,
)
from .internal.router_state import (
    DeliveryDependency as DeliveryDependency,
)
from .internal.router_state import (
    IdempotencyKey as IdempotencyKey,
)
from .internal.router_state import (
    IfMatch as IfMatch,
)
from .internal.router_state import (
    ManifestDiscoveryDependency,
)
from .internal.router_state import (
    RequestRevisionFile as RequestRevisionFile,
)
from .internal.router_state import (
    RestoreRevisionRequest as RestoreRevisionRequest,
)
from .internal.router_state import (
    ReviewRequest as ReviewRequest,
)
from .internal.router_state import (
    RevisionFileDependency as RevisionFileDependency,
)
from .internal.router_state import (
    RevisionQuery as RevisionQuery,
)
from .internal.router_state import (
    RevisionThreadAfter as RevisionThreadAfter,
)
from .internal.router_state import (
    RevisionThreadLimit as RevisionThreadLimit,
)
from .internal.router_state import (
    SaveDraftRequest as SaveDraftRequest,
)
from .internal.router_state import (
    ServiceDependency as ServiceDependency,
)
from .internal.router_state import (
    StatusQuery as StatusQuery,
)
from .internal.router_state import (
    SubmitRequest as SubmitRequest,
)
from .internal.router_state import (
    _etag as _etag,
)
from .internal.router_state import (
    _no_store as _no_store,
)
from .internal.router_state import (
    _request_id as _request_id,
)
from .internal.router_state import (
    configure_annotation as configure_annotation,
)
from .internal.router_state import (
    configure_manifest_discovery as configure_manifest_discovery,
)
from .internal.router_state import (
    get_manifest_discovery as get_manifest_discovery,
)
from .internal.router_state import (
    get_annotation_auth as get_annotation_auth,
)
from .internal.router_state import (
    get_annotation_delivery_service as get_annotation_delivery_service,
)
from .internal.router_state import (
    get_annotation_service as get_annotation_service,
)
from .internal.router_state import (
    get_auto_annotation_job_service as get_auto_annotation_job_service,
)
from .internal.router_state import (
    get_revision_file_service as get_revision_file_service,
)
from .model_router import router as model_router
from .models import (
    AnnotationApprovedV1,
    AnnotationCurrent,
    AnnotationDraft,
    AnnotationHistory,
    AnnotationReview,
    AnnotationRevision,
    AnnotationRevisionThreadPage,
    AnnotationSubmission,
    AnnotationTask,
    AutoAnnotationCapability,
    ExclusionRange,
    RevisionOrigin,
    TagSchemaVersion,
)

router = APIRouter(prefix="/api/v1", tags=["annotation"])
router.include_router(delivery_router)
router.include_router(logical_router)
router.include_router(model_router)


@router.post(
    "/projects/{project_id}/tag-schemas",
    response_model=TagSchemaVersion,
    status_code=201,
)
def create_tag_schema_version(
    project_id: str,
    command: CreateTagSchemaVersionRequest,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
) -> TagSchemaVersion:
    _no_store(response)
    return service.create_tag_schema_version(
        project_id=project_id,
        name=command.name,
        document=command.document,
        compatible_targets=command.compatible_targets,
        schema_id=command.schema_id,
        version=command.version,
        actor=auth,
    )


@router.get(
    "/projects/{project_id}/tag-schemas/{schema_id}/versions",
    response_model=list[TagSchemaVersion],
)
def list_tag_schema_versions(
    project_id: str,
    schema_id: str,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
) -> tuple[TagSchemaVersion, ...]:
    _no_store(response)
    return service.list_tag_schema_versions(project_id=project_id, schema_id=schema_id, actor=auth)


@router.get(
    "/projects/{project_id}/tag-schemas/{schema_id}/versions/{version}",
    response_model=TagSchemaVersion,
)
def get_tag_schema_version(
    project_id: str,
    schema_id: str,
    version: int,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
) -> TagSchemaVersion:
    _no_store(response)
    return service.get_tag_schema_version(
        project_id=project_id,
        schema_id=schema_id,
        version=version,
        actor=auth,
    )


@router.post(
    "/projects/{project_id}/tag-schemas/{schema_id}/versions/{version}/publish",
    response_model=TagSchemaVersion,
)
def publish_tag_schema_version(
    project_id: str,
    schema_id: str,
    version: int,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
) -> TagSchemaVersion:
    _no_store(response)
    return service.publish_tag_schema_version(
        project_id=project_id,
        schema_id=schema_id,
        version=version,
        actor=auth,
    )


@router.get(
    "/projects/{project_id}/annotation-tasks",
    response_model=list[AnnotationTask],
)
def list_annotation_tasks(
    project_id: str,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
    status: StatusQuery = None,
    assignee_id: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
    collection_task_id: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
    limit: Annotated[int | None, Query(ge=1, le=500)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> tuple[AnnotationTask, ...]:
    _no_store(response)
    return service.list_tasks(
        project_id=project_id,
        actor=auth,
        status=status,
        assignee_id=assignee_id,
        collection_task_id=collection_task_id,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/annotations/revisions",
    response_model=AnnotationRevisionThreadPage,
    responses={
        200: {
            "headers": {
                "Cache-Control": {
                    "required": True,
                    "schema": {"type": "string"},
                }
            }
        },
        400: {"description": "Scope headers or the cursor are invalid."},
    },
)
def list_annotation_revision_threads(
    request: Request,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
    status: StatusQuery = None,
    origin: Annotated[RevisionOrigin | None, Query()] = None,
    after: RevisionThreadAfter = None,
    limit: RevisionThreadLimit = 25,
) -> AnnotationRevisionThreadPage:
    """List current immutable revision threads for the selected project and region."""

    _no_store(response)
    request_id = _request_id(request, default="annotation-revision-list")
    project_id = request.headers.get("X-Project-ID")
    region_code = request.headers.get("X-Region-Code")
    if project_id is None or region_code is None:
        # get_annotation_auth rejects this first in normal composition; the explicit
        # check keeps dependency-overridden router tests fail-closed too.
        raise problem(
            status=400,
            code="PROJECT_SCOPE_REQUIRED",
            title="Project scope required",
            detail="X-Project-ID and X-Region-Code are required for revision threads.",
        )
    return service.list_revision_threads(
        project_id=project_id,
        region_code=region_code,
        actor=auth,
        request_id=request_id,
        status=status,
        origin=origin,
        after=after,
        limit=limit,
    )


@router.get("/annotation-tasks/{task_id}", response_model=AnnotationTask)
def get_annotation_task(
    task_id: str,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
) -> AnnotationTask:
    _no_store(response)
    task = service.read_task(task_id, auth)
    _etag(response, task)
    return task


@router.get(
    "/projects/{project_id}/regions/{region_code}/annotation-tasks/{task_id}/manifest-discovery",
    response_model=ManifestDiscoveryV1,
)
def get_annotation_task_manifest_discovery(
    project_id: str,
    region_code: str,
    task_id: str,
    response: Response,
    service: ServiceDependency,
    manifest_discovery: ManifestDiscoveryDependency,
    auth: AuthDependency,
) -> ManifestDiscoveryV1:
    """Return only the persisted discovery for this authorized task's rollout."""

    _no_store(response)
    task = service.read_task(task_id, auth)
    if task.project_id != project_id or task.region_code != region_code:
        raise problem(
            status=404,
            code="ANNOTATION_TASK_NOT_FOUND",
            title="Annotation task not found",
            detail="The task does not exist in the selected project and Region.",
        )
    discovery = manifest_discovery.find(
        project_id=project_id,
        region_code=region_code,
        rollout_id=task.rollout_id,
    )
    if discovery is None:
        raise problem(
            status=404,
            code="MANIFEST_DISCOVERY_NOT_FOUND",
            title="Manifest discovery not found",
            detail="No manifest discovery exists for this rollout in the selected Region.",
        )
    return discovery


@router.post("/annotation-tasks/{task_id}/claim", response_model=AnnotationTask)
def claim_annotation_task(
    task_id: str,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
) -> AnnotationTask:
    _no_store(response)
    task = service.claim(task_id, auth)
    _etag(response, task)
    return task


@router.get("/annotation-tasks/{task_id}/draft", response_model=AnnotationDraft)
def get_annotation_draft(
    task_id: str,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
) -> AnnotationDraft:
    _no_store(response)
    draft = service.get_draft(task_id, auth)
    response.headers["ETag"] = draft.etag
    return draft


@router.get("/annotation-tasks/{task_id}/current", response_model=AnnotationCurrent)
def get_annotation_current(
    task_id: str,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
) -> AnnotationCurrent:
    _no_store(response)
    current = service.get_current(task_id, auth)
    response.headers["ETag"] = current.etag
    return current


@router.post(
    "/annotation-tasks/{task_id}/revisions",
    response_model=AnnotationRevision,
    status_code=201,
)
def save_annotation_draft(
    task_id: str,
    command: SaveDraftRequest,
    response: Response,
    if_match: IfMatch,
    service: ServiceDependency,
    auth: AuthDependency,
) -> AnnotationRevision:
    _no_store(response)
    revision = service.save_draft(
        task_id,
        auth,
        command.operations,
        tags=command.tags,
        episode_outcome=command.episode_outcome,
        expected_revision=command.expected_revision,
        if_match=if_match,
        client_mutation_id=command.client_mutation_id,
    )
    response.headers["ETag"] = service.read_task(task_id, auth).etag
    return revision


@router.post(
    "/annotation-tasks/{task_id}/revisions:restore",
    response_model=AnnotationRevision,
    status_code=201,
)
def restore_annotation_revision(
    task_id: str,
    command: RestoreRevisionRequest,
    response: Response,
    if_match: IfMatch,
    service: ServiceDependency,
    auth: AuthDependency,
) -> AnnotationRevision:
    """Create a new immutable annotation data revision from an earlier revision."""

    _no_store(response)
    revision = service.restore_revision(
        task_id,
        auth,
        target_revision=command.target_revision,
        expected_revision=command.expected_revision,
        if_match=if_match,
        client_mutation_id=command.client_mutation_id,
    )
    response.headers["ETag"] = service.read_task(task_id, auth).etag
    return revision


@router.get(
    "/annotation-tasks/{task_id}/revisions",
    response_model=list[AnnotationRevision],
)
def list_annotation_revisions(
    task_id: str,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
) -> tuple[AnnotationRevision, ...]:
    _no_store(response)
    return service.list_revisions(task_id, auth)


@router.get(
    "/annotation-tasks/{task_id}/revisions/{revision}",
    response_model=AnnotationRevision,
)
def get_annotation_revision(
    task_id: str,
    revision: int,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
) -> AnnotationRevision:
    _no_store(response)
    return service.get_revision(task_id, revision, auth)


@router.post(
    "/annotation-tasks/{task_id}/submit",
    response_model=AnnotationSubmission,
    status_code=201,
)
def submit_annotation_revision(
    task_id: str,
    command: SubmitRequest,
    response: Response,
    if_match: IfMatch,
    idempotency_key: IdempotencyKey,
    service: ServiceDependency,
    auth: AuthDependency,
) -> AnnotationSubmission:
    _no_store(response)
    submission = service.submit_for_review(
        task_id,
        auth,
        expected_revision=command.expected_revision,
        if_match=if_match,
        idempotency_key=idempotency_key,
        submission_kind=command.submission_kind,
        reason=command.reason,
    )
    task = service.read_task(task_id, auth)
    _etag(response, task)
    return submission


@router.get(
    "/annotation-tasks/{task_id}/submissions",
    response_model=list[AnnotationSubmission],
)
def list_annotation_submissions(
    task_id: str,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
) -> tuple[AnnotationSubmission, ...]:
    _no_store(response)
    return service.list_submissions(task_id, auth)


@router.get(
    "/annotation-tasks/{task_id}/submissions/{submission_id}",
    response_model=AnnotationSubmission,
)
def get_annotation_submission(
    task_id: str,
    submission_id: str,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
) -> AnnotationSubmission:
    _no_store(response)
    return service.get_submission(task_id, submission_id, auth)


@router.post("/annotation-tasks/{task_id}/reviews", response_model=AnnotationTask)
def review_annotation_revision(
    task_id: str,
    command: ReviewRequest,
    response: Response,
    if_match: IfMatch,
    service: ServiceDependency,
    auth: AuthDependency,
) -> AnnotationTask:
    _no_store(response)
    service.review(
        task_id,
        auth,
        command.decision,
        revision=command.revision,
        submission_id=command.submission_id,
        if_match=if_match,
        comment=command.comment,
    )
    task = service.read_task(task_id, auth)
    _etag(response, task)
    return task


@router.get(
    "/annotation-tasks/{task_id}/reviews",
    response_model=list[AnnotationReview],
)
def list_annotation_reviews(
    task_id: str,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
) -> tuple[AnnotationReview, ...]:
    _no_store(response)
    return service.list_reviews(task_id, auth)


@router.get("/annotation-tasks/{task_id}/history", response_model=AnnotationHistory)
def get_annotation_history(
    task_id: str,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
) -> AnnotationHistory:
    _no_store(response)
    return service.get_history(task_id, auth)


@router.get(
    "/annotation-tasks/{task_id}/exclusions",
    response_model=list[ExclusionRange],
)
def get_effective_exclusions(
    task_id: str,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
    revision: RevisionQuery = None,
) -> tuple[ExclusionRange, ...]:
    _no_store(response)
    return service.effective_exclusions(task_id, revision=revision, actor=auth)


@router.get(
    "/projects/{project_id}/rollouts/{rollout_id}/approved-annotation",
    response_model=AnnotationApprovedV1,
)
def get_approved_annotation(
    project_id: str,
    rollout_id: str,
    response: Response,
    service: ServiceDependency,
    auth: AuthDependency,
) -> AnnotationApprovedV1:
    _no_store(response)
    return service.approved_snapshot(project_id=project_id, rollout_id=rollout_id, actor=auth)


@router.get(
    "/capabilities/auto-annotation",
    response_model=AutoAnnotationCapability,
)
def get_auto_annotation_capability(response: Response) -> AutoAnnotationCapability:
    _no_store(response)
    return _router_state._auto_jobs.capability() if _router_state._auto_jobs is not None else _router_state._auto_provider.capability()


@router.post(
    "/annotation-tasks/{task_id}/auto-annotation",
    response_model=AutoAnnotationJob,
    status_code=202,
)
def request_auto_annotation(
    task_id: str,
    command: AutoAnnotationRequest,
    response: Response,
    request: Request,
    auth: AuthDependency,
    jobs: AutoJobDependency,
    idempotency_key: IdempotencyKey,
) -> AutoAnnotationJob:
    _no_store(response)
    capability = jobs.capability()
    descriptor = capability.providers[0] if capability.providers else None
    provider_name = command.provider or (None if descriptor is None else descriptor.provider)
    model = command.model or (None if descriptor is None else descriptor.models[0])
    if provider_name is None or model is None:
        raise problem(
            status=503,
            code="AUTO_ANNOTATION_PROVIDER_UNAVAILABLE",
            title="Automatic annotation provider unavailable",
            detail="No automatic annotation provider or model is configured.",
        )
    request_id = _request_id(request)
    job = jobs.create(
        auth=auth,
        task_id=task_id,
        source_revision=command.revision,
        provider_name=provider_name,
        model=model,
        input_selection=command.input_selection,
        idempotency_key=idempotency_key,
        request_id=request_id,
    )
    response.headers["Location"] = (
        f"/api/v1/annotation-tasks/{task_id}/auto-annotation-jobs/{job.job_id}"
    )
    return job


@router.get(
    "/annotation-tasks/{task_id}/auto-annotation-jobs/{job_id}",
    response_model=AutoAnnotationJob,
)
def get_auto_annotation_job(
    task_id: str,
    job_id: str,
    response: Response,
    auth: AuthDependency,
    jobs: AutoJobDependency,
) -> AutoAnnotationJob:
    _no_store(response)
    return jobs.get(auth=auth, task_id=task_id, job_id=job_id)


@router.post(
    "/annotation-tasks/{task_id}/auto-annotation-jobs/{job_id}:cancel",
    response_model=AutoAnnotationJob,
)
def cancel_auto_annotation_job(
    task_id: str,
    job_id: str,
    response: Response,
    request: Request,
    auth: AuthDependency,
    jobs: AutoJobDependency,
) -> AutoAnnotationJob:
    _no_store(response)
    return jobs.cancel(
        auth=auth,
        task_id=task_id,
        job_id=job_id,
        request_id=_request_id(request),
    )


@router.post(
    "/annotation-tasks/{task_id}/auto-annotation-jobs/{job_id}:retry",
    response_model=AutoAnnotationJob,
    status_code=202,
)
def retry_auto_annotation_job(
    task_id: str,
    job_id: str,
    response: Response,
    request: Request,
    auth: AuthDependency,
    jobs: AutoJobDependency,
) -> AutoAnnotationJob:
    _no_store(response)
    request_id = _request_id(request)
    job = jobs.retry(
        auth=auth,
        task_id=task_id,
        job_id=job_id,
        request_id=request_id,
    )
    return job


@router.post(
    "/annotation-tasks/{task_id}/auto-annotation-jobs/{job_id}:apply",
    response_model=AnnotationRevision,
)
def apply_auto_annotation_job(
    task_id: str,
    job_id: str,
    command: ApplyAutoAnnotationRequest,
    response: Response,
    request: Request,
    if_match: IfMatch,
    service: ServiceDependency,
    auth: AuthDependency,
    jobs: AutoJobDependency,
) -> AnnotationRevision:
    _no_store(response)
    revision = jobs.apply(
        auth=auth,
        task_id=task_id,
        job_id=job_id,
        expected_revision=command.expected_revision,
        if_match=if_match,
        tags=command.tags,
        operations=command.operations,
        request_id=_request_id(request),
    )
    response.headers["ETag"] = service.read_task(task_id, auth).etag
    return revision
