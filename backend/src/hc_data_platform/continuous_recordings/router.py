from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response

from hc_data_platform.annotation.internal.router_state import get_annotation_service
from hc_data_platform.core.context import select_request_scope
from hc_data_platform.core.errors import problem
from hc_data_platform.episode_store.dependencies import PackageServices
from hc_data_platform.security.http import VerifiedAuth
from hc_data_platform.security.scope import ScopeGuard

from .frame_trimming import (
    FrameTrimBatchResponse,
    FrameTrimRequest,
    apply_dataset_frame_trim,
    preview_dataset_frame_trim,
)

from .asset_models import (
    AuthorizeRecordingAssetPartsCommand,
    CompleteRecordingAssetCommand,
    CreateRecordingUploadCommand,
    EpisodeProcessing,
    EpisodeProcessingPage,
    EpisodeVideoSourceEnvelope,
    RecordingAssetPartGrant,
    RecordingSensorWindow,
    RecordingUploadEnvelope,
    RecordingUploadGrant,
    RecordingVideoSourceEnvelope,
    RetryEpisodeCommand,
)
from .asset_repository import InMemoryRecordingAssetRepository
from .models import (
    ContinuousRecordingEnvelope,
    ContinuousRecordingPage,
    DiscardRecordingQualityCommand,
    FinalizeSliceCommand,
    ProposeModelSlicesCommand,
    RecordingStatus,
    RetryRecordingQualityCommand,
    SaveSliceDraftCommand,
    SliceRevisionEnvelope,
)
from .repository import InMemoryContinuousRecordingRepository
from .service import ContinuousRecordingService

router = APIRouter(
    prefix="/api/v1/projects/{project_id}/regions/{region_code}/continuous-recordings",
    tags=["continuous-recordings"],
)
_service: ContinuousRecordingService | None = None
_default_repository = InMemoryContinuousRecordingRepository()
_default_asset_repository = InMemoryRecordingAssetRepository()

PROBLEM_RESPONSES: dict[int | str, dict[str, Any]] = {
    status: {
        "description": "The continuous-recording request could not be completed.",
        "content": {
            "application/problem+json": {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}
        },
    }
    for status in (400, 401, 403, 404, 409, 412, 422, 500)
}


def configure_continuous_recordings(service: ContinuousRecordingService | None) -> None:
    global _service
    _service = service


def get_continuous_recording_service() -> ContinuousRecordingService:
    if _service is not None:
        return _service
    return ContinuousRecordingService(
        _default_repository,
        _default_asset_repository,
    )


Service = Annotated[ContinuousRecordingService, Depends(get_continuous_recording_service)]
OrganizationHeader = Annotated[str, Header(alias="X-Organization-Id", min_length=1, max_length=128)]
IfMatch = Annotated[str, Header(alias="If-Match", min_length=4, max_length=64)]


def _request_id(request: Request) -> str:
    value = getattr(request.state, "request_id", None)
    return value if isinstance(value, str) and value else "request-id-unavailable"


def _recording_headers(response: Response, *, etag: str) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["ETag"] = etag


@router.post(
    "/uploads",
    operation_id="beginContinuousRecordingUpload",
    response_model=RecordingUploadGrant,
    status_code=201,
    responses=PROBLEM_RESPONSES,
)
def begin_continuous_recording_upload(
    project_id: str,
    region_code: str,
    command: CreateRecordingUploadCommand,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    service: Service,
) -> RecordingUploadGrant:
    response.headers["Cache-Control"] = "no-store"
    return service.begin_upload(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        command=command,
        actor_id=auth.subject_id,
    )


@router.get(
    "/uploads/{upload_id}",
    operation_id="getContinuousRecordingUpload",
    response_model=RecordingUploadEnvelope,
    responses=PROBLEM_RESPONSES,
)
def get_continuous_recording_upload(
    project_id: str,
    region_code: str,
    upload_id: UUID,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    service: Service,
) -> RecordingUploadEnvelope:
    response.headers["Cache-Control"] = "no-store"
    return service.get_upload(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        upload_id=upload_id,
    )


@router.post(
    "/uploads/{upload_id}/assets/{asset_id}:authorize-parts",
    operation_id="authorizeContinuousRecordingAssetParts",
    response_model=RecordingAssetPartGrant,
    responses=PROBLEM_RESPONSES,
)
def authorize_continuous_recording_asset_parts(
    project_id: str,
    region_code: str,
    upload_id: UUID,
    asset_id: UUID,
    command: AuthorizeRecordingAssetPartsCommand,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    service: Service,
) -> RecordingAssetPartGrant:
    response.headers["Cache-Control"] = "no-store"
    return service.authorize_asset_parts(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        upload_id=upload_id,
        asset_id=asset_id,
        command=command,
    )


@router.post(
    "/uploads/{upload_id}/assets/{asset_id}:complete",
    operation_id="completeContinuousRecordingAsset",
    response_model=RecordingUploadEnvelope,
    responses=PROBLEM_RESPONSES,
)
def complete_continuous_recording_asset(
    project_id: str,
    region_code: str,
    upload_id: UUID,
    asset_id: UUID,
    command: CompleteRecordingAssetCommand,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    service: Service,
) -> RecordingUploadEnvelope:
    response.headers["Cache-Control"] = "no-store"
    return service.complete_asset(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        upload_id=upload_id,
        asset_id=asset_id,
        command=command,
    )


@router.post(
    "/uploads/{upload_id}:commit",
    operation_id="commitContinuousRecordingUpload",
    response_model=ContinuousRecordingEnvelope,
    responses=PROBLEM_RESPONSES,
)
def commit_continuous_recording_upload(
    project_id: str,
    region_code: str,
    upload_id: UUID,
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    service: Service,
) -> ContinuousRecordingEnvelope:
    result = service.commit_upload(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        upload_id=upload_id,
        actor_id=auth.subject_id,
        request_id=_request_id(request),
    )
    _recording_headers(response, etag=result.data.etag)
    return result


@router.post("/{recording_id}/quality:discard", operation_id="discardRecordingQuality",
             response_model=ContinuousRecordingEnvelope, responses=PROBLEM_RESPONSES)
def discard_recording_quality(project_id: str, region_code: str, recording_id: str,
                              command: DiscardRecordingQualityCommand, auth: VerifiedAuth,
                              organization_id: OrganizationHeader, service: Service):
    return service.discard_quality(
        auth=auth, organization_id=organization_id, project_id=project_id,
                                   region_code=region_code, recording_id=recording_id,
                                   report_sha256=command.report_sha256)


@router.post(
    "/{recording_id}/quality:retry",
    operation_id="retryRecordingQuality",
    response_model=ContinuousRecordingEnvelope,
    responses=PROBLEM_RESPONSES,
)
def retry_recording_quality(
    project_id: str, region_code: str, recording_id: str,
    command: RetryRecordingQualityCommand, auth: VerifiedAuth,
    organization_id: OrganizationHeader, service: Service,
) -> ContinuousRecordingEnvelope:
    return service.retry_quality(
        auth=auth, organization_id=organization_id, project_id=project_id,
        region_code=region_code, recording_id=recording_id, request_id=str(command.request_id),
    )


@router.get(
    "",
    operation_id="listContinuousRecordings",
    response_model=ContinuousRecordingPage,
    responses=PROBLEM_RESPONSES,
)
def list_continuous_recordings(
    project_id: str,
    region_code: str,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    service: Service,
    status: RecordingStatus | None = None,
    collection_task_id: str | None = Query(default=None, min_length=1, max_length=128),
    q: str | None = Query(default=None, max_length=256),
    limit: int | None = Query(default=None, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> ContinuousRecordingPage:
    response.headers["Cache-Control"] = "no-store"
    return service.list(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        status=status,
        collection_task_id=collection_task_id,
        q=q,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{recording_id}",
    operation_id="getContinuousRecording",
    response_model=ContinuousRecordingEnvelope,
    responses=PROBLEM_RESPONSES,
)
def get_continuous_recording(
    project_id: str,
    region_code: str,
    recording_id: str,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    service: Service,
) -> ContinuousRecordingEnvelope:
    result = service.get(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        recording_id=recording_id,
    )
    _recording_headers(response, etag=result.data.etag)
    return result


@router.put(
    "/{recording_id}/slice-draft",
    operation_id="saveContinuousRecordingSliceDraft",
    response_model=SliceRevisionEnvelope,
    responses=PROBLEM_RESPONSES,
)
def save_continuous_recording_slice_draft(
    project_id: str,
    region_code: str,
    recording_id: str,
    command: SaveSliceDraftCommand,
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    if_match: IfMatch,
    service: Service,
) -> SliceRevisionEnvelope:
    result = service.save_draft(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        recording_id=recording_id,
        command=command,
        if_match=if_match,
        actor_id=auth.subject_id,
        request_id=_request_id(request),
    )
    _recording_headers(response, etag=result.recording.etag)
    return result


@router.post(
    "/{recording_id}/slice-proposals",
    operation_id="proposeContinuousRecordingSlices",
    response_model=SliceRevisionEnvelope,
    responses=PROBLEM_RESPONSES,
)
def propose_continuous_recording_slices(
    project_id: str,
    region_code: str,
    recording_id: str,
    command: ProposeModelSlicesCommand,
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    if_match: IfMatch,
    service: Service,
) -> SliceRevisionEnvelope:
    result = service.propose_model_slices(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        recording_id=recording_id,
        command=command,
        if_match=if_match,
        actor_id=auth.subject_id,
        request_id=_request_id(request),
    )
    _recording_headers(response, etag=result.recording.etag)
    return result


@router.post(
    "/{recording_id}/slice-draft:finalize",
    operation_id="finalizeContinuousRecordingSlices",
    response_model=SliceRevisionEnvelope,
    responses=PROBLEM_RESPONSES,
)
def finalize_continuous_recording_slices(
    project_id: str,
    region_code: str,
    recording_id: str,
    command: FinalizeSliceCommand,
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    if_match: IfMatch,
    service: Service,
) -> SliceRevisionEnvelope:
    result = service.finalize(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        recording_id=recording_id,
        expected_draft_revision=command.expected_draft_revision,
        if_match=if_match,
        actor_id=auth.subject_id,
        request_id=_request_id(request),
    )
    _recording_headers(response, etag=result.recording.etag)
    return result


@router.get(
    "/{recording_id}/episodes",
    operation_id="listContinuousRecordingEpisodes",
    response_model=EpisodeProcessingPage,
    responses=PROBLEM_RESPONSES,
)
def list_continuous_recording_episodes(
    project_id: str,
    region_code: str,
    recording_id: str,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    service: Service,
) -> EpisodeProcessingPage:
    response.headers["Cache-Control"] = "no-store"
    return service.list_episode_processing(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        recording_id=recording_id,
    )


@router.post(
    "/{recording_id}/episodes/{episode_id}:retry",
    operation_id="retryContinuousRecordingEpisode",
    response_model=EpisodeProcessing,
    responses=PROBLEM_RESPONSES,
)
def retry_continuous_recording_episode(
    project_id: str,
    region_code: str,
    recording_id: str,
    episode_id: str,
    command: RetryEpisodeCommand,
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    service: Service,
) -> EpisodeProcessing:
    response.headers["Cache-Control"] = "no-store"
    return service.retry_episode(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        recording_id=recording_id,
        episode_id=episode_id,
        command=command,
        actor_id=auth.subject_id,
        request_id=_request_id(request),
    )


@router.post(
    "/{recording_id}/episodes/{episode_id}:discard",
    operation_id="discardContinuousRecordingEpisode",
    response_model=EpisodeProcessing,
    responses=PROBLEM_RESPONSES,
)
def discard_continuous_recording_episode(
    project_id: str,
    region_code: str,
    recording_id: str,
    episode_id: str,
    command: RetryEpisodeCommand,
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    service: Service,
) -> EpisodeProcessing:
    response.headers["Cache-Control"] = "no-store"
    return service.retry_episode(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        recording_id=recording_id,
        episode_id=episode_id,
        command=command,
        actor_id=auth.subject_id,
        request_id=_request_id(request),
        discard=True,
    )


@router.get(
    "/{recording_id}/sensor-window",
    operation_id="readContinuousRecordingSensorWindow",
    response_model=RecordingSensorWindow,
    responses=PROBLEM_RESPONSES,
)
def read_continuous_recording_sensor_window(
    project_id: str,
    region_code: str,
    recording_id: str,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    service: Service,
    topic: Annotated[str | None, Query(min_length=1, max_length=512)] = None,
    start_offset_ns: Annotated[str, Query(pattern=r"^(?:0|[1-9][0-9]*)$")] = "0",
    end_offset_ns: Annotated[str, Query(pattern=r"^(?:0|[1-9][0-9]*)$")] = "4000000000",
    maximum_samples: Annotated[int, Query(ge=1, le=10_000)] = 5_000,
) -> RecordingSensorWindow:
    response.headers["Cache-Control"] = "no-store"
    return service.read_recording_sensor_window(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        recording_id=recording_id,
        topic=topic,
        start_offset_ns=int(start_offset_ns),
        end_offset_ns=int(end_offset_ns),
        maximum_samples=maximum_samples,
    )


@router.get(
    "/{recording_id}/video-sources",
    operation_id="authorizeContinuousRecordingVideos",
    response_model=RecordingVideoSourceEnvelope,
    responses=PROBLEM_RESPONSES,
)
def authorize_continuous_recording_videos(
    project_id: str,
    region_code: str,
    recording_id: str,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    service: Service,
    original_rgb: bool = False,
) -> RecordingVideoSourceEnvelope:
    response.headers["Cache-Control"] = "no-store"
    return service.authorize_recording_videos(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        recording_id=recording_id, original_rgb=original_rgb,
    )


@router.get(
    "/{recording_id}/episodes/{episode_id}/video-sources",
    operation_id="authorizeContinuousRecordingEpisodeVideos",
    response_model=EpisodeVideoSourceEnvelope,
    responses=PROBLEM_RESPONSES,
)
def authorize_continuous_recording_episode_videos(
    project_id: str,
    region_code: str,
    recording_id: str,
    episode_id: str,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    service: Service,
) -> EpisodeVideoSourceEnvelope:
    response.headers["Cache-Control"] = "no-store"
    return service.authorize_episode_videos(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        recording_id=recording_id,
        episode_id=episode_id,
    )


@router.post(
    "/frame-trim:preview",
    operation_id="previewDatasetFrameTrim",
    response_model=FrameTrimBatchResponse,
    responses=PROBLEM_RESPONSES,
)
def preview_frame_trim(
    project_id: str,
    region_code: str,
    command: FrameTrimRequest,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    packages: PackageServices,
) -> FrameTrimBatchResponse:
    response.headers["Cache-Control"] = "no-store"
    ScopeGuard.require(auth, project_id, region_code, organization_id)
    auth.require_capability("dataset.read", project_id, organization_id)
    auth.require_capability("annotation_task.read", project_id, organization_id)
    if packages is None:
        raise problem(
            status=503,
            code="EPISODE_PACKAGES_UNAVAILABLE",
            title="Episode package service unavailable",
            detail="Episode package service is not configured.",
        )
    select_request_scope(project_id, region_code, organization_id=organization_id)
    return preview_dataset_frame_trim(
        packages=packages,
        annotation_service=get_annotation_service(),
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        request=command,
    )


@router.post(
    "/frame-trim:apply",
    operation_id="applyDatasetFrameTrim",
    response_model=FrameTrimBatchResponse,
    responses=PROBLEM_RESPONSES,
)
def apply_frame_trim(
    project_id: str,
    region_code: str,
    command: FrameTrimRequest,
    response: Response,
    auth: VerifiedAuth,
    organization_id: OrganizationHeader,
    packages: PackageServices,
) -> FrameTrimBatchResponse:
    response.headers["Cache-Control"] = "no-store"
    ScopeGuard.require(auth, project_id, region_code, organization_id)
    auth.require_capability("dataset.read", project_id, organization_id)
    auth.require_capability("annotation_task.read", project_id, organization_id)
    auth.require_capability("annotation.save", project_id, organization_id)
    if command.auto_approve:
        auth.require_capability("annotation.submit", project_id, organization_id)
        auth.require_capability("annotation.review", project_id, organization_id)
    if packages is None:
        raise problem(
            status=503,
            code="EPISODE_PACKAGES_UNAVAILABLE",
            title="Episode package service unavailable",
            detail="Episode package service is not configured.",
        )
    select_request_scope(project_id, region_code, organization_id=organization_id)
    return apply_dataset_frame_trim(
        packages=packages,
        annotation_service=get_annotation_service(),
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        request=command,
    )
