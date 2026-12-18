"""Version bootstrap, schema/manifest/inventory inspection, review, and deletion routes."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request, Response

from hc_data_platform.security.http import VerifiedAuth

from ..models import (
    DatasetPageApproveReviewCommand,
    DatasetPageApproveReviewResult,
    DatasetPageDeletionPreflight,
    DatasetPageDeletionPreflightCommand,
    DatasetPageDiffJobCommand,
    DatasetPageEpisodeRevisionEnvelope,
    DatasetPageJobAccepted,
    DatasetPageOperationalInventoryEnvelope,
    DatasetPageRequiredStorageEnvelope,
    DatasetPageReturnReviewCommand,
    DatasetPageReturnReviewData,
    DatasetPageReturnReviewEnvelope,
    DatasetPageReturnReviewOutputVersion,
    DatasetPageReviewChecksCommand,
    DatasetPageReviewChecksEnvelope,
    DatasetPageVersionBootstrapEnvelope,
    DatasetPageVersionManifestEnvelope,
    DatasetPageVersionSchemaEnvelope,
)
from .router_deps import (
    PROBLEM_RESPONSES,
    IdempotencyKey,
    IfMatch,
    OperationalInventorySort,
    OperationalRevision,
    OptionalCursor,
    OrganizationHeader,
    RegionHeader,
    RequiredStorageSort,
    ServiceDependency,
    SnapshotToken,
    _no_store,
    _request_id,
)

version_router = APIRouter(tags=["datasets"])


@version_router.get(
    "/{dataset_id}/versions/{version_id}/bootstrap",
    operation_id="getDatasetVersionBootstrap",
    response_model=DatasetPageVersionBootstrapEnvelope,
    responses=PROBLEM_RESPONSES,
)
def get_dataset_version_bootstrap(
    project_id: str,
    dataset_id: str,
    version_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
) -> DatasetPageVersionBootstrapEnvelope:
    _no_store(response)
    return service.version_bootstrap(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        version_id=version_id,
        request_id=_request_id(request),
    )


@version_router.get(
    "/{dataset_id}/versions/{version_id}/episode-revisions/{revision_id}",
    operation_id="getEpisodeRevision",
    response_model=DatasetPageEpisodeRevisionEnvelope,
    responses=PROBLEM_RESPONSES,
)
def get_episode_revision(
    project_id: str,
    dataset_id: str,
    version_id: str,
    revision_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
    snapshot_token: SnapshotToken,
) -> DatasetPageEpisodeRevisionEnvelope:
    _no_store(response)
    return service.episode_revision(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        version_id=version_id,
        revision_id=revision_id,
        snapshot_token=snapshot_token,
        request_id=_request_id(request),
    )


@version_router.get(
    "/{dataset_id}/versions/{version_id}/manifest",
    operation_id="getVersionManifest",
    response_model=DatasetPageVersionManifestEnvelope,
    responses=PROBLEM_RESPONSES,
)
def get_version_manifest(
    project_id: str,
    dataset_id: str,
    version_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
    after: OptionalCursor = None,
    before: OptionalCursor = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> DatasetPageVersionManifestEnvelope:
    _no_store(response)
    return service.manifest(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        version_id=version_id,
        after=after,
        before=before,
        limit=limit,
        request_id=_request_id(request),
    )


@version_router.get(
    "/{dataset_id}/versions/{version_id}/schema",
    operation_id="getVersionSchema",
    response_model=DatasetPageVersionSchemaEnvelope,
    responses=PROBLEM_RESPONSES,
)
def get_version_schema(
    project_id: str,
    dataset_id: str,
    version_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
    snapshot_token: SnapshotToken,
) -> DatasetPageVersionSchemaEnvelope:
    _no_store(response)
    return service.version_schema(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        version_id=version_id,
        snapshot_token=snapshot_token,
        request_id=_request_id(request),
    )


@version_router.get(
    "/{dataset_id}/versions/{version_id}/required-storage",
    operation_id="listRequiredStorage",
    response_model=DatasetPageRequiredStorageEnvelope,
    responses=PROBLEM_RESPONSES,
)
def list_required_storage(
    project_id: str,
    dataset_id: str,
    version_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
    snapshot_token: SnapshotToken,
    sort: RequiredStorageSort = "role:asc,object_id:asc",
    after: OptionalCursor = None,
    before: OptionalCursor = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> DatasetPageRequiredStorageEnvelope:
    del sort
    _no_store(response)
    return service.required_storage(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        version_id=version_id,
        snapshot_token=snapshot_token,
        after=after,
        before=before,
        limit=limit,
        request_id=_request_id(request),
    )


@version_router.get(
    "/{dataset_id}/versions/{version_id}/operational-inventory",
    operation_id="listOperationalInventory",
    response_model=DatasetPageOperationalInventoryEnvelope,
    responses=PROBLEM_RESPONSES,
)
def list_operational_inventory(
    project_id: str,
    dataset_id: str,
    version_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
    operational_revision: OperationalRevision,
    sort: OperationalInventorySort = "created_at:desc,inventory_id:desc",
    after: OptionalCursor = None,
    before: OptionalCursor = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> DatasetPageOperationalInventoryEnvelope:
    del sort
    _no_store(response)
    return service.operational_inventory(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        version_id=version_id,
        operational_revision=operational_revision,
        after=after,
        before=before,
        limit=limit,
        request_id=_request_id(request),
    )


@version_router.post(
    "/{dataset_id}/versions/{version_id}/review-checks",
    operation_id="runVersionReviewChecks",
    response_model=DatasetPageReviewChecksEnvelope,
    responses=PROBLEM_RESPONSES,
)
def run_version_review_checks(
    project_id: str,
    dataset_id: str,
    version_id: str,
    command: DatasetPageReviewChecksCommand,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    if_match: IfMatch,
    service: ServiceDependency,
) -> DatasetPageReviewChecksEnvelope:
    _no_store(response)
    return service.review_checks(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        version_id=version_id,
        command=command,
        if_match=if_match,
        request_id=_request_id(request),
    )


@version_router.post(
    "/{dataset_id}/versions/{version_id}:approve",
    operation_id="approveVersionReview",
    response_model=DatasetPageApproveReviewResult,
    status_code=202,
    responses=PROBLEM_RESPONSES,
)
def approve_version_review(
    project_id: str,
    dataset_id: str,
    version_id: str,
    command: DatasetPageApproveReviewCommand,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    if_match: IfMatch,
    idempotency_key: IdempotencyKey,
    service: ServiceDependency,
) -> DatasetPageApproveReviewResult:
    outcome = service.approve_review(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        version_id=version_id,
        command=command,
        if_match=if_match,
        idempotency_key=idempotency_key,
        request_id=_request_id(request),
    )
    _no_store(response)
    response.headers["Idempotency-Replayed"] = "true" if outcome.replayed else "false"
    return DatasetPageApproveReviewResult(
        **outcome.record.model_dump(),
        request_id=_request_id(request),
    )


@version_router.post(
    "/{dataset_id}/versions/{version_id}:return",
    operation_id="returnVersionReview",
    response_model=DatasetPageReturnReviewEnvelope,
    responses=PROBLEM_RESPONSES,
)
def return_version_review(
    project_id: str,
    dataset_id: str,
    version_id: str,
    command: DatasetPageReturnReviewCommand,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    if_match: IfMatch,
    idempotency_key: IdempotencyKey,
    service: ServiceDependency,
) -> DatasetPageReturnReviewEnvelope:
    outcome = service.return_review(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        version_id=version_id,
        command=command,
        if_match=if_match,
        idempotency_key=idempotency_key,
        request_id=_request_id(request),
    )
    _no_store(response)
    response.headers["Idempotency-Replayed"] = "true" if outcome.replayed else "false"
    record = outcome.record
    return DatasetPageReturnReviewEnvelope(
        data=DatasetPageReturnReviewData(
            scope=record.scope,
            review_decision=record.review_decision,
            findings=record.findings,
            review_finding_ids=record.review_finding_ids,
            output_version=DatasetPageReturnReviewOutputVersion(
                id=record.output_version_id,
                version_token=record.version_token,
            ),
            successor_draft_id=record.successor_draft_id,
            supersedes_draft_id=record.supersedes_draft_id,
            returned_from_version_id=record.returned_from_version_id,
            returned_from_review_decision_id=record.returned_from_review_decision_id,
        ),
        meta=service.mutation_meta(request_id=_request_id(request)),
    )


@version_router.post(
    "/{dataset_id}/versions/{version_id}/diff-jobs",
    operation_id="createVersionDiffJob",
    response_model=DatasetPageJobAccepted,
    status_code=202,
    responses=PROBLEM_RESPONSES,
)
def create_version_diff_job(
    project_id: str,
    dataset_id: str,
    version_id: str,
    command: DatasetPageDiffJobCommand,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    if_match: IfMatch,
    idempotency_key: IdempotencyKey,
    service: ServiceDependency,
) -> DatasetPageJobAccepted:
    outcome = service.create_diff_job(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        version_id=version_id,
        command=command,
        if_match=if_match,
        idempotency_key=idempotency_key,
        request_id=_request_id(request),
    )
    _no_store(response)
    response.headers["Idempotency-Replayed"] = "true" if outcome.replayed else "false"
    return DatasetPageJobAccepted(
        job=outcome.record.job,
        scope=outcome.record.scope,
        request_id=_request_id(request),
    )


@version_router.post(
    "/{dataset_id}/deletion-checks",
    operation_id="preflightDatasetDeletion",
    response_model=DatasetPageDeletionPreflight,
    responses=PROBLEM_RESPONSES,
)
def preflight_dataset_deletion(
    project_id: str,
    dataset_id: str,
    command: DatasetPageDeletionPreflightCommand,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    if_match: IfMatch,
    idempotency_key: IdempotencyKey,
    service: ServiceDependency,
) -> DatasetPageDeletionPreflight:
    _no_store(response)
    return service.deletion_preflight(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        version_id=None,
        command=command,
        if_match=if_match,
        idempotency_key=idempotency_key,
        request_id=_request_id(request),
    )


@version_router.post(
    "/{dataset_id}/versions/{version_id}/deletion-checks",
    operation_id="preflightVersionDeletion",
    response_model=DatasetPageDeletionPreflight,
    responses=PROBLEM_RESPONSES,
)
def preflight_version_deletion(
    project_id: str,
    dataset_id: str,
    version_id: str,
    command: DatasetPageDeletionPreflightCommand,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    if_match: IfMatch,
    idempotency_key: IdempotencyKey,
    service: ServiceDependency,
) -> DatasetPageDeletionPreflight:
    _no_store(response)
    return service.deletion_preflight(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        version_id=version_id,
        command=command,
        if_match=if_match,
        idempotency_key=idempotency_key,
        request_id=_request_id(request),
    )
