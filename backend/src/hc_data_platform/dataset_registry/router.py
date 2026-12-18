"""Formal P05 dataset-page aggregate routes."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request, Response

from hc_data_platform.security.http import VerifiedAuth

from .display_labels import DisplayLabelRequest, DisplayLabelResponse
from .internal.repository_contracts import (
    DatasetPageEpisodeFilters,
    DatasetPageSourceProvenanceFilters,
    DatasetPageVersionFilters,
)
from .internal.router_deps import (
    PROBLEM_RESPONSES as PROBLEM_RESPONSES,
)
from .internal.router_deps import (
    ChannelMatch as ChannelMatch,
)
from .internal.router_deps import (
    CollectionTaskQuery as CollectionTaskQuery,
)
from .internal.router_deps import (
    DatasetEpisodeSort as DatasetEpisodeSort,
)
from .internal.router_deps import (
    DatasetSort as DatasetSort,
)
from .internal.router_deps import (
    DatasetSourceProvenanceSort as DatasetSourceProvenanceSort,
)
from .internal.router_deps import (
    DatasetTaskQuery as DatasetTaskQuery,
)
from .internal.router_deps import (
    DatasetVersionSort as DatasetVersionSort,
)
from .internal.router_deps import (
    IdempotencyKey as IdempotencyKey,
)
from .internal.router_deps import (
    OptionalCursor as OptionalCursor,
)
from .internal.router_deps import (
    OptionalDate as OptionalDate,
)
from .internal.router_deps import (
    OptionalDateTime as OptionalDateTime,
)
from .internal.router_deps import (
    OptionalQueryText as OptionalQueryText,
)
from .internal.router_deps import (
    OptionalSnapshotToken as OptionalSnapshotToken,
)
from .internal.router_deps import (
    OrganizationHeader as OrganizationHeader,
)
from .internal.router_deps import (
    RegionHeader as RegionHeader,
)
from .internal.router_deps import (
    RepeatedQuery as RepeatedQuery,
)
from .internal.router_deps import (
    ServiceDependency as ServiceDependency,
)
from .internal.router_deps import (
    WorkflowStateQuery as WorkflowStateQuery,
)
from .internal.router_deps import (
    _filters,
    _no_store,
    _request_id,
)
from .internal.router_deps import (
    configure_dataset_page as configure_dataset_page,
)
from .internal.router_deps import (
    get_dataset_page_service as get_dataset_page_service,
)
from .internal.version_routes import (
    approve_version_review as approve_version_review,
)
from .internal.version_routes import (
    create_version_diff_job as create_version_diff_job,
)
from .internal.version_routes import (
    get_dataset_version_bootstrap as get_dataset_version_bootstrap,
)
from .internal.version_routes import (
    get_episode_revision as get_episode_revision,
)
from .internal.version_routes import (
    get_version_manifest as get_version_manifest,
)
from .internal.version_routes import (
    get_version_schema as get_version_schema,
)
from .internal.version_routes import (
    list_operational_inventory as list_operational_inventory,
)
from .internal.version_routes import (
    list_required_storage as list_required_storage,
)
from .internal.version_routes import (
    preflight_dataset_deletion as preflight_dataset_deletion,
)
from .internal.version_routes import (
    preflight_version_deletion as preflight_version_deletion,
)
from .internal.version_routes import (
    return_version_review as return_version_review,
)
from .internal.version_routes import (
    run_version_review_checks as run_version_review_checks,
)
from .internal.version_routes import (
    version_router,
)
from .models import (
    CreateDatasetCommand,
    DatasetPageBootstrapEnvelope,
    DatasetPageCapabilitiesEnvelope,
    DatasetPageDatasetEnvelope,
    DatasetPageEpisodeListEnvelope,
    DatasetPageEpisodeRevisionHistoryEnvelope,
    DatasetPageFacetsEnvelope,
    DatasetPageListEnvelope,
    DatasetPageSourceProvenanceListEnvelope,
    DatasetPageSummaryEnvelope,
    DatasetPageVersionCapacityEnvelope,
    DatasetPageVersionListEnvelope,
    DatasetPageVersionSchemaSummaryEnvelope,
)

router = APIRouter(prefix="/api/v1/projects/{project_id}/datasets", tags=["datasets"])
router.include_router(version_router)


@router.post(
    ":display-labels", response_model=DisplayLabelResponse, operation_id="resolveDataDisplayLabels"
)
def resolve_display_labels(
    project_id: str,
    command: DisplayLabelRequest,
    response: Response,
    auth: VerifiedAuth,
    service: ServiceDependency,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
) -> DisplayLabelResponse:
    _no_store(response)
    return service.display_labels(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        command=command,
    )


@router.get(
    "",
    operation_id="listDatasets",
    response_model=DatasetPageListEnvelope,
    responses=PROBLEM_RESPONSES,
)
def list_datasets(
    project_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
    q: OptionalQueryText = None,
    robot_model_id: OptionalQueryText = None,
    robot_id: OptionalQueryText = None,
    collection_task_id: CollectionTaskQuery = None,
    task: DatasetTaskQuery = None,
    tag: OptionalQueryText = None,
    scene: OptionalQueryText = None,
    asset_state: OptionalQueryText = None,
    workflow_state: WorkflowStateQuery = None,
    storage_class: OptionalQueryText = None,
    channels: RepeatedQuery = None,
    channel_match: ChannelMatch = "all",
    created_from: OptionalDate = None,
    created_to: OptionalDate = None,
    sort: DatasetSort = "activity_at:desc,dataset_id:desc",
    after: OptionalCursor = None,
    before: OptionalCursor = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> DatasetPageListEnvelope:
    _no_store(response)
    return service.list_datasets(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        filters=_filters(
            q=q,
            robot_model_id=robot_model_id,
            robot_id=robot_id,
            collection_task_id=collection_task_id,
            task=task,
            tag=tag,
            scene=scene,
            asset_state=asset_state,
            workflow_state=workflow_state,
            storage_class=storage_class,
            channels=channels,
            channel_match=channel_match,
            created_from=created_from,
            created_to=created_to,
        ),
        sort=sort,
        after=after,
        before=before,
        limit=limit,
        request_id=_request_id(request),
    )


@router.get(
    ":page-capabilities",
    operation_id="getDatasetsPageCapabilities",
    response_model=DatasetPageCapabilitiesEnvelope,
    responses=PROBLEM_RESPONSES,
)
def get_page_capabilities(
    project_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
) -> DatasetPageCapabilitiesEnvelope:
    _no_store(response)
    return service.capabilities(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        request_id=_request_id(request),
    )


@router.get(
    ":summary",
    operation_id="getDatasetSummary",
    response_model=DatasetPageSummaryEnvelope,
    responses=PROBLEM_RESPONSES,
)
def get_dataset_summary(
    project_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
    q: OptionalQueryText = None,
    robot_model_id: OptionalQueryText = None,
    robot_id: OptionalQueryText = None,
    task: DatasetTaskQuery = None,
    tag: OptionalQueryText = None,
    scene: OptionalQueryText = None,
    asset_state: OptionalQueryText = None,
    workflow_state: WorkflowStateQuery = None,
    storage_class: OptionalQueryText = None,
    channels: RepeatedQuery = None,
    channel_match: ChannelMatch = "all",
    created_from: OptionalDate = None,
    created_to: OptionalDate = None,
) -> DatasetPageSummaryEnvelope:
    _no_store(response)
    return service.summary(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        filters=_filters(
            q=q,
            robot_model_id=robot_model_id,
            robot_id=robot_id,
            task=task,
            tag=tag,
            scene=scene,
            asset_state=asset_state,
            workflow_state=workflow_state,
            storage_class=storage_class,
            channels=channels,
            channel_match=channel_match,
            created_from=created_from,
            created_to=created_to,
        ),
        request_id=_request_id(request),
    )


@router.get(
    ":facets",
    operation_id="getDatasetFacets",
    response_model=DatasetPageFacetsEnvelope,
    responses=PROBLEM_RESPONSES,
)
def get_dataset_facets(
    project_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
    q: OptionalQueryText = None,
    robot_model_id: OptionalQueryText = None,
    robot_id: OptionalQueryText = None,
    task: DatasetTaskQuery = None,
    tag: OptionalQueryText = None,
    scene: OptionalQueryText = None,
    asset_state: OptionalQueryText = None,
    workflow_state: WorkflowStateQuery = None,
    storage_class: OptionalQueryText = None,
    channels: RepeatedQuery = None,
    channel_match: ChannelMatch = "all",
    created_from: OptionalDate = None,
    created_to: OptionalDate = None,
) -> DatasetPageFacetsEnvelope:
    _no_store(response)
    return service.facets(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        filters=_filters(
            q=q,
            robot_model_id=robot_model_id,
            robot_id=robot_id,
            task=task,
            tag=tag,
            scene=scene,
            asset_state=asset_state,
            workflow_state=workflow_state,
            storage_class=storage_class,
            channels=channels,
            channel_match=channel_match,
            created_from=created_from,
            created_to=created_to,
        ),
        request_id=_request_id(request),
    )


@router.post(
    "",
    operation_id="createDataset",
    response_model=DatasetPageDatasetEnvelope,
    status_code=201,
    responses=PROBLEM_RESPONSES,
)
def create_dataset(
    project_id: str,
    command: CreateDatasetCommand,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    idempotency_key: IdempotencyKey,
    service: ServiceDependency,
) -> DatasetPageDatasetEnvelope:
    outcome = service.create_dataset(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        command=command,
        idempotency_key=idempotency_key,
        request_id=_request_id(request),
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["ETag"] = outcome.record.dataset.etag
    response.headers["Idempotency-Replayed"] = "true" if outcome.replayed else "false"
    return service.dataset_envelope(
        record=outcome.record.dataset,
        auth=auth,
        request_id=_request_id(request),
    )


@router.get(
    "/{dataset_id}/bootstrap",
    operation_id="getDatasetBootstrap",
    response_model=DatasetPageBootstrapEnvelope,
    responses=PROBLEM_RESPONSES,
)
def get_dataset_bootstrap(
    project_id: str,
    dataset_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
) -> DatasetPageBootstrapEnvelope:
    _no_store(response)
    return service.bootstrap(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        request_id=_request_id(request),
    )


@router.get(
    "/{dataset_id}/versions",
    operation_id="listDatasetVersions",
    response_model=DatasetPageVersionListEnvelope,
    responses=PROBLEM_RESPONSES,
)
def list_dataset_versions(
    project_id: str,
    dataset_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
    q: OptionalQueryText = None,
    version_kind: OptionalQueryText = None,
    version_status: OptionalQueryText = None,
    sort: DatasetVersionSort = "created_at:desc,version_id:desc",
    after: OptionalCursor = None,
    before: OptionalCursor = None,
    limit: int = Query(default=20, ge=1, le=50),
) -> DatasetPageVersionListEnvelope:
    _no_store(response)
    return service.list_versions(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        filters=DatasetPageVersionFilters(query=q, kind=version_kind, status=version_status),
        sort=sort,
        after=after,
        before=before,
        limit=limit,
        request_id=_request_id(request),
    )


@router.get(
    "/{dataset_id}/versions/{version_id}/schema-summary",
    operation_id="getDatasetVersionSchemaSummary",
    response_model=DatasetPageVersionSchemaSummaryEnvelope,
    responses=PROBLEM_RESPONSES,
)
def get_dataset_version_schema_summary(
    project_id: str,
    dataset_id: str,
    version_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
) -> DatasetPageVersionSchemaSummaryEnvelope:
    _no_store(response)
    return service.schema_summary(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        version_id=version_id,
        request_id=_request_id(request),
    )


@router.get(
    "/{dataset_id}/versions/{version_id}/source-provenance",
    operation_id="listDatasetVersionSourceProvenance",
    response_model=DatasetPageSourceProvenanceListEnvelope,
    responses=PROBLEM_RESPONSES,
)
def list_dataset_version_source_provenance(
    project_id: str,
    dataset_id: str,
    version_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
    q: OptionalQueryText = None,
    source_id: OptionalQueryText = None,
    sort: DatasetSourceProvenanceSort = "registered_at:desc,provenance_id:desc",
    after: OptionalCursor = None,
    before: OptionalCursor = None,
    limit: int = Query(default=20, ge=1, le=50),
) -> DatasetPageSourceProvenanceListEnvelope:
    _no_store(response)
    return service.list_source_provenance(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        version_id=version_id,
        filters=DatasetPageSourceProvenanceFilters(query=q, source_id=source_id),
        sort=sort,
        after=after,
        before=before,
        limit=limit,
        request_id=_request_id(request),
    )


@router.get(
    "/{dataset_id}/versions/{version_id}/capacity-facts",
    operation_id="getDatasetVersionCapacityFacts",
    response_model=DatasetPageVersionCapacityEnvelope,
    responses=PROBLEM_RESPONSES,
)
def get_dataset_version_capacity_facts(
    project_id: str,
    dataset_id: str,
    version_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
) -> DatasetPageVersionCapacityEnvelope:
    _no_store(response)
    return service.capacity(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        version_id=version_id,
        request_id=_request_id(request),
    )


@router.get(
    "/{dataset_id}/versions/{version_id}/episodes",
    operation_id="listVersionEpisodes",
    response_model=DatasetPageEpisodeListEnvelope,
    responses=PROBLEM_RESPONSES,
)
def list_version_episodes(
    project_id: str,
    dataset_id: str,
    version_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
    snapshot_token: OptionalSnapshotToken = None,
    q: OptionalQueryText = None,
    task: OptionalQueryText = None,
    robot_id: OptionalQueryText = None,
    success_state: OptionalQueryText = None,
    started_from: OptionalDateTime = None,
    started_to: OptionalDateTime = None,
    included: bool | None = None,
    review_status: RepeatedQuery = None,
    has_finding: bool | None = None,
    change_type: RepeatedQuery = None,
    sort: DatasetEpisodeSort = "ordinal:asc,episode_id:asc",
    after: OptionalCursor = None,
    before: OptionalCursor = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> DatasetPageEpisodeListEnvelope:
    _no_store(response)
    return service.list_episodes(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        version_id=version_id,
        filters=DatasetPageEpisodeFilters(
            query=q,
            task=task,
            robot_id=robot_id,
            success_state=success_state,
            started_from=started_from,
            started_to=started_to,
            included=included,
            review_statuses=tuple(review_status or ()),
            has_finding=has_finding,
            change_types=tuple(change_type or ()),
        ),
        sort=sort,
        after=after,
        before=before,
        limit=limit,
        snapshot_token=snapshot_token,
        request_id=_request_id(request),
    )


@router.get(
    "/{dataset_id}/episodes/{episode_id}/revision-history",
    operation_id="listEpisodeRevisionHistory",
    response_model=DatasetPageEpisodeRevisionHistoryEnvelope,
    responses=PROBLEM_RESPONSES,
)
def list_episode_revision_history(
    project_id: str,
    dataset_id: str,
    episode_id: str,
    response: Response,
    request: Request,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    region_code: RegionHeader,
    service: ServiceDependency,
    after: OptionalCursor = None,
    before: OptionalCursor = None,
    limit: int = Query(default=20, ge=1, le=50),
) -> DatasetPageEpisodeRevisionHistoryEnvelope:
    _no_store(response)
    return service.episode_revision_history(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        dataset_id=dataset_id,
        episode_id=episode_id,
        after=after,
        before=before,
        limit=limit,
        request_id=_request_id(request),
    )
