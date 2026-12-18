"""Verified tenant/capability boundary for immutable Episode data versions."""

from contextlib import contextmanager
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Header, Query
from fastapi.responses import FileResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from hc_data_platform.core.context import current_request_context
from hc_data_platform.core.errors import problem
from hc_data_platform.security.http import VerifiedAuth, authorize_scope

from .delivery_router import router as delivery_router
from .dependencies import PackageServices
from .derivation_router import router as derivation_router
from .detail.models import EpisodeDetail, EpisodeFileGrant, EpisodeFilePage
from .detail.service import file_page, open_download, read_detail
from .detail.traceback import router as trace_router
from .download import complete_archive
from .errors import PackageConflict
from .governance.releases import (
    CollectionRelease,
    CollectionReleasePreflight,
    PublishCollectionRelease,
)
from .governance.review_models import (
    EpisodeDataReview,
    EpisodeDataReviewAction,
    EpisodeDataReviewPage,
    SubmitEpisodeDataReview,
)
from .migration_annotations import read_annotation_migration
from .models import DataVersionRef
from .preview_access import authorize_episode_preview
from .previews import EpisodePreviewGrant
from .quality import EpisodeQualityView, read_episode_quality
from .reader import DepthPixelValue, PackageStepWindow

BASE = (
    "/projects/{project_id}/regions/{region_code}/datasets/{dataset_id}"
    "/episodes/{episode_id}/data-versions"
)
VERSION = BASE + "/{data_version_id}"
RELEASES = "/projects/{project_id}/regions/{region_code}/datasets/{dataset_id}/collection-releases"
router = APIRouter(prefix="/api/v1", tags=["episode_data"])
router.include_router(delivery_router)
router.include_router(derivation_router)
router.include_router(trace_router)


@contextmanager
def authorized_releases(packages, auth, project_id, region_code, dataset_id, *, publish=False):
    organization = current_request_context().organization_id
    authorize_scope(
        auth,
        project_id,
        "dataset_version.publish" if publish else "dataset_version.read",
        region_code,
        organization,
    )
    authorize_scope(auth, project_id, "annotation_task.read", region_code, organization)
    if packages is None:
        raise problem(
            status=503,
            code="EPISODE_PACKAGES_UNAVAILABLE",
            title="Episode data unavailable",
            detail="Episode package service is not configured.",
        )
    try:
        yield packages.releases
    except KeyError as exc:
        raise problem(
            status=404,
            code="COLLECTION_RELEASE_NOT_FOUND",
            title="Release not found",
            detail="The collection release is unavailable in this scope.",
        ) from exc
    except PackageConflict as exc:
        raise problem(
            status=409,
            code="COLLECTION_RELEASE_CONFLICT",
            title="Release conflict",
            detail=str(exc),
        ) from exc
    except PermissionError as exc:
        raise problem(
            status=403,
            code="COLLECTION_RELEASE_FORBIDDEN",
            title="Release forbidden",
            detail="The collection is outside the authorized scope.",
        ) from exc
    except ValueError as exc:
        raise problem(
            status=422,
            code="COLLECTION_RELEASE_INVALID",
            title="Invalid release request",
            detail=str(exc),
        ) from exc


@router.post(RELEASES + "/preflight", response_model=CollectionReleasePreflight)
def collection_release_preflight(
    project_id: str,
    region_code: str,
    dataset_id: str,
    command: PublishCollectionRelease,
    auth: VerifiedAuth,
    packages: PackageServices,
    response: Response,
):
    with authorized_releases(
        packages, auth, project_id, region_code, dataset_id, publish=True
    ) as service:
        response.headers["Cache-Control"] = "no-store"
        return service.preflight(dataset_id, command)


@router.post(RELEASES, response_model=CollectionRelease, status_code=201)
def publish_collection_release(
    project_id: str,
    region_code: str,
    dataset_id: str,
    command: PublishCollectionRelease,
    auth: VerifiedAuth,
    packages: PackageServices,
    response: Response,
):
    with authorized_releases(
        packages, auth, project_id, region_code, dataset_id, publish=True
    ) as service:
        response.headers["Cache-Control"] = "no-store"
        return service.publish(dataset_id, command)


@router.get(RELEASES + "/{dataset_version}", response_model=CollectionRelease)
def collection_release(
    project_id: str,
    region_code: str,
    dataset_id: str,
    dataset_version: str,
    auth: VerifiedAuth,
    packages: PackageServices,
    response: Response,
):
    with authorized_releases(packages, auth, project_id, region_code, dataset_id) as service:
        response.headers["Cache-Control"] = "no-store"
        return service.get(dataset_id, dataset_version)


@contextmanager
def authorized(packages, auth, project_id, region_code, dataset_id, episode_id, *, download=False, preview=False, version_id=None, manifest=False):
    organization = current_request_context().organization_id
    if not organization:
        raise problem(
            status=422,
            code="ORGANIZATION_SCOPE_REQUIRED",
            title="Organization scope required",
            detail="Select an organization before reading Episode data.",
        )
    action = "dataset_version.read"
    if download or manifest:
        operation = "dataset_version.download_manifest" if manifest else "dataset_version.download_raw"
        action = auth.resource_action(operation,
            (f"version:{version_id}", f"dataset:{dataset_id}"), project_id, organization)
    if preview:
        authorize_episode_preview(packages, auth, organization, project_id, region_code,
                                  dataset_id, episode_id=episode_id, version_id=version_id)
    else:
        authorize_scope(auth, project_id, action, region_code, organization)
    if packages is None:
        raise problem(
            status=503,
            code="EPISODE_PACKAGES_UNAVAILABLE",
            title="Episode data unavailable",
            detail="Episode package service is not configured.",
        )
    try:
        identity = packages.repository.identity(dataset_id, episode_id)
        yield packages, identity
    except KeyError as exc:
        raise problem(
            status=404,
            code="EPISODE_DATA_NOT_FOUND",
            title="Episode data not found",
            detail="The requested Episode version or modality is unavailable in this scope.",
        ) from exc
    except PermissionError as exc:
        raise problem(
            status=403,
            code="EPISODE_DATA_FORBIDDEN",
            title="Episode data forbidden",
            detail="This data reference is outside the authorized scope.",
        ) from exc
    except PackageConflict as exc:
        raise problem(
            status=409,
            code="EPISODE_PACKAGE_INTEGRITY_FAILED",
            title="Episode package integrity failed",
            detail="The committed package files could not be verified.",
        ) from exc
    except ValueError as exc:
        raise problem(
            status=422,
            code="EPISODE_DATA_REQUEST_INVALID",
            title="Invalid Episode request",
            detail="The requested range, feature or unit is invalid for this data version.",
        ) from exc


@router.get(BASE, response_model=list[DataVersionRef])
def versions(
    project_id: str,
    region_code: str,
    dataset_id: str,
    episode_id: str,
    auth: VerifiedAuth,
    packages: PackageServices,
    before: int | None = Query(None, ge=1),
    limit: int = Query(100, ge=1, le=100),
):
    with authorized(packages, auth, project_id, region_code, dataset_id, episode_id) as (
        service,
        identity,
    ):
        return service.repository.list_versions(identity, before=before, limit=limit)


@router.get(VERSION)
def detail(
    project_id: str,
    region_code: str,
    dataset_id: str,
    episode_id: str,
    data_version_id: str,
    auth: VerifiedAuth,
    packages: PackageServices,
    view: Literal["full", "annotation"] = "full",
):
    with authorized(packages, auth, project_id, region_code, dataset_id, episode_id,
                    preview=True, version_id=data_version_id) as (
        service,
        identity,
    ):
        package = service.files.open(identity, data_version_id)
        metadata = {
            "data": package.receipt.data,
            "info": package.document("meta/info.json"),
            "modalities": package.document("hc/modalities.json"),
        }
        if view == "annotation":
            return metadata
        return {
            **metadata,
            **{
                name: package.document(f"hc/{name}.json")
                for name in ("source", "calibration", "quality", "conversion_report")
            },
            "download": {
                "kind": "complete_episode",
                "includes_collected_depth": True,
                "excluded_modalities": [],
            },
        }


@router.get(VERSION + "/steps", response_model=PackageStepWindow)
def steps(
    project_id: str,
    region_code: str,
    dataset_id: str,
    episode_id: str,
    data_version_id: str,
    auth: VerifiedAuth,
    packages: PackageServices,
    start_step: int = Query(ge=0),
    end_step: int = Query(ge=0),
    columns: Annotated[list[str] | None, Query()] = None,
):
    with authorized(packages, auth, project_id, region_code, dataset_id, episode_id, preview=True, version_id=data_version_id) as (
        service,
        identity,
    ):
        return service.steps.read_steps(
            identity, data_version_id, start_step, end_step, columns=columns
        )


@router.get(
    VERSION + "/annotation-migrations/{mapping_id}",
    response_class=Response,
    responses={200: {"content": {"application/json": {"schema": {"type": "object"}}}}},
)
def annotation_migration_json(
    project_id: str,
    region_code: str,
    dataset_id: str,
    episode_id: str,
    data_version_id: str,
    mapping_id: str,
    auth: VerifiedAuth,
    packages: PackageServices,
):
    with authorized(
        packages, auth, project_id, region_code, dataset_id, episode_id, download=True, version_id=data_version_id
    ) as (
        service,
        identity,
    ):
        authorize_scope(
            auth, project_id, "annotation_task.read", region_code, identity.organization_id
        )
        data = service.repository.get(identity, data_version_id).data
        body, checksum = read_annotation_migration(
            service.repository, service.committer.storage, data, mapping_id
        )
        return Response(
            content=body,
            media_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="{quote(mapping_id, safe="")}.json"',
                "Cache-Control": "private, no-store",
                "X-HC-SHA256": checksum,
                "X-Content-Type-Options": "nosniff",
            },
        )


@router.get(VERSION + "/overview", response_model=EpisodeDetail)
def overview(
    project_id: str,
    region_code: str,
    dataset_id: str,
    episode_id: str,
    data_version_id: str,
    auth: VerifiedAuth,
    packages: PackageServices,
    response: Response,
    delivery_id: str | None = Query(None, pattern=r"^ad_[0-9a-f]{64}$"),
    annotation_task_id: str | None = Query(None, min_length=1, max_length=256),
):
    response.headers["Cache-Control"] = "no-store"
    with authorized(packages, auth, project_id, region_code, dataset_id, episode_id, preview=True, version_id=data_version_id) as (
        service,
        identity,
    ):
        return read_detail(
            service,
            service.files.open(identity, data_version_id),
            auth,
            delivery_id=delivery_id,
            annotation_task_id=annotation_task_id,
        )


@router.get(VERSION + "/manifest")
def download_package_manifest(project_id: str, region_code: str, dataset_id: str, episode_id: str,
                              data_version_id: str, auth: VerifiedAuth, packages: PackageServices,
                              response: Response):
    with authorized(packages, auth, project_id, region_code, dataset_id, episode_id,
                    manifest=True, version_id=data_version_id) as (service, identity):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Disposition"] = 'attachment; filename="manifest.json"'
        return service.files.open(identity, data_version_id).manifest


@router.get(VERSION + "/files", response_model=EpisodeFilePage)
def package_files(
    project_id: str,
    region_code: str,
    dataset_id: str,
    episode_id: str,
    data_version_id: str,
    auth: VerifiedAuth,
    packages: PackageServices,
    response: Response,
    after: str | None = Query(None, pattern=r"^[0-9a-f]{64}$"),
    limit: int = Query(50, ge=1, le=100),
):
    response.headers["Cache-Control"] = "no-store"
    with authorized(packages, auth, project_id, region_code, dataset_id, episode_id) as (
        service,
        identity,
    ):
        return file_page(
            service.files.open(identity, data_version_id), auth, after=after, limit=limit
        )


@router.post(VERSION + "/files/{file_id}/authorize", response_model=EpisodeFileGrant)
def authorize_file_download(
    project_id: str,
    region_code: str,
    dataset_id: str,
    episode_id: str,
    data_version_id: str,
    file_id: str,
    auth: VerifiedAuth,
    packages: PackageServices,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    with authorized(
        packages, auth, project_id, region_code, dataset_id, episode_id, download=True, version_id=data_version_id
    ) as (
        service,
        identity,
    ):
        package = service.files.open(identity, data_version_id)
        entry, stream = open_download(service, package, file_id, auth.subject_id)
        stream.close()
        head = package.storage.head(f"{package.receipt.data.package_prefix}/{entry.path}")
        if head is None or head.size != entry.size:
            raise PackageConflict("download object is missing or changed")
        url = package.storage.presign_read(
            f"{package.receipt.data.package_prefix}/{entry.path}",
            300,
            download_name=entry.path.rsplit("/", 1)[-1],
        )
        return EpisodeFileGrant(
            data=package.receipt.data,
            file_id=file_id,
            sha256=entry.sha256,
            size=entry.size,
            url=url,
        )


@router.get(VERSION + "/files/{file_id}/download")
def package_file_download(
    project_id: str,
    region_code: str,
    dataset_id: str,
    episode_id: str,
    data_version_id: str,
    file_id: str,
    auth: VerifiedAuth,
    packages: PackageServices,
):
    with authorized(
        packages, auth, project_id, region_code, dataset_id, episode_id, download=True, version_id=data_version_id
    ) as (
        service,
        identity,
    ):
        entry, stream = open_download(
            service, service.files.open(identity, data_version_id), file_id, auth.subject_id
        )
        return StreamingResponse(
            iter(lambda: stream.read(1024 * 1024), b""),
            media_type=entry.media_type,
            headers={
                "Cache-Control": "no-store",
                "Content-Length": str(entry.size),
                "X-Content-SHA256": entry.sha256,
                "Content-Disposition": "attachment; filename*=UTF-8''"
                + quote(entry.path.rsplit("/", 1)[-1], safe=""),
            },
            background=BackgroundTask(stream.close),
        )


@router.get(VERSION + "/quality", response_model=EpisodeQualityView)
def fixed_quality(
    project_id: str,
    region_code: str,
    dataset_id: str,
    episode_id: str,
    data_version_id: str,
    auth: VerifiedAuth,
    packages: PackageServices,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    with authorized(packages, auth, project_id, region_code, dataset_id, episode_id, preview=True, version_id=data_version_id) as (
        service,
        identity,
    ):
        return read_episode_quality(service.files.open(identity, data_version_id))


@router.get(VERSION + "/data-reviews", response_model=EpisodeDataReviewPage)
def data_review_history(
    project_id: str,
    region_code: str,
    dataset_id: str,
    episode_id: str,
    data_version_id: str,
    auth: VerifiedAuth,
    packages: PackageServices,
    response: Response,
    before: int | None = Query(None, ge=1),
    limit: int = Query(25, ge=1, le=100),
):
    response.headers["Cache-Control"] = "no-store"
    with authorized(packages, auth, project_id, region_code, dataset_id, episode_id,
                    preview=True, version_id=data_version_id) as (
        service,
        identity,
    ):
        page = service.data_reviews.list(identity, data_version_id, before=before, limit=limit)
        actions = []
        for action, capabilities in (
            ("SUBMIT_DATA_REVIEW", ("dataset_version.review",)),
            ("LINK_ANNOTATION_TAG", ("dataset_version.review", "annotation_task.read")),
        ):
            allowed = all(
                auth.has_capability(capability, project_id, identity.organization_id)
                for capability in capabilities
            )
            actions.append(
                EpisodeDataReviewAction(
                    action=action,
                    allowed=allowed,
                    required_capabilities=capabilities,
                    denied_reason=None if allowed else "MISSING_CAPABILITY",
                )
            )
        return page.model_copy(update={"allowed_actions": tuple(actions)})


@router.post(VERSION + "/data-reviews", response_model=EpisodeDataReview, status_code=201)
def submit_data_review(
    project_id: str,
    region_code: str,
    dataset_id: str,
    episode_id: str,
    data_version_id: str,
    command: SubmitEpisodeDataReview,
    auth: VerifiedAuth,
    packages: PackageServices,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=256)],
):
    response.headers["Cache-Control"] = "no-store"
    scoped_review = auth.has_capability("role.reviewer", project_id, current_request_context().organization_id)
    with authorized(packages, auth, project_id, region_code, dataset_id, episode_id,
                    preview=scoped_review, version_id=data_version_id) as (
        service,
        identity,
    ):
        authorize_scope(
            auth, project_id, "dataset_version.review", region_code, identity.organization_id
        )
        if any(location.tag is not None for location in command.locations):
            authorize_scope(
                auth, project_id, "annotation_task.read", region_code, identity.organization_id
            )
        return service.data_reviews.submit(
            identity,
            data_version_id,
            command,
            actor_id=auth.subject_id,
            idempotency_key=idempotency_key,
        )


@router.post(VERSION + "/media/{feature}/authorize", response_model=EpisodePreviewGrant)
def authorize_preview(
    project_id: str,
    region_code: str,
    dataset_id: str,
    episode_id: str,
    data_version_id: str,
    feature: str,
    auth: VerifiedAuth,
    packages: PackageServices,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    with authorized(packages, auth, project_id, region_code, dataset_id, episode_id, preview=True, version_id=data_version_id) as (
        service,
        identity,
    ):
        return service.previews.authorize(
            identity, data_version_id, feature, actor_id=auth.subject_id
        )


@router.get(VERSION + "/depth/{feature}/{frame_index}")
def depth(
    project_id: str,
    region_code: str,
    dataset_id: str,
    episode_id: str,
    data_version_id: str,
    feature: str,
    frame_index: int,
    auth: VerifiedAuth,
    packages: PackageServices,
    unit: Literal["m", "mm"] = "mm",
    representation: Literal["metadata", "npz", "png"] = "metadata",
):
    with authorized(packages, auth, project_id, region_code, dataset_id, episode_id, preview=True, version_id=data_version_id) as (
        service,
        identity,
    ):
        frame = service.depth.read(identity, data_version_id, feature, frame_index, unit=unit)
        if representation == "metadata":
            return frame.metadata()
        content = frame.binary() if representation == "npz" else frame.preview_png()
        return Response(
            content,
            media_type="application/x-npz" if representation == "npz" else "image/png",
            headers={
                "Cache-Control": "no-store",
                "X-HC-Depth-Unit": unit,
                "X-HC-Depth-Quantized": "true",
            },
        )


@router.get(VERSION + "/depth/{feature}/{frame_index}/pixel", response_model=DepthPixelValue)
def depth_pixel(
    project_id: str,
    region_code: str,
    dataset_id: str,
    episode_id: str,
    data_version_id: str,
    feature: str,
    frame_index: int,
    auth: VerifiedAuth,
    packages: PackageServices,
    response: Response,
    x: int = Query(ge=0),
    y: int = Query(ge=0),
    unit: Literal["m", "mm"] = "m",
):
    response.headers["Cache-Control"] = "no-store"
    with authorized(packages, auth, project_id, region_code, dataset_id, episode_id, preview=True, version_id=data_version_id) as (
        service,
        identity,
    ):
        return service.depth.read(identity, data_version_id, feature, frame_index, unit=unit).pixel(
            x, y
        )


@router.get(VERSION + "/download")
def download(
    project_id: str,
    region_code: str,
    dataset_id: str,
    episode_id: str,
    data_version_id: str,
    auth: VerifiedAuth,
    packages: PackageServices,
):
    with authorized(
        packages, auth, project_id, region_code, dataset_id, episode_id, download=True, version_id=data_version_id
    ) as (
        service,
        identity,
    ):
        package = service.files.open(identity, data_version_id)
        from .download_names import episode_download_name

        filename = episode_download_name(service.repository, (package.receipt.data,))
        path, temporary = complete_archive(package, service.directory / "downloads")
        from .export_file_names import record_files

        record_files(service.repository, [(filename, data_version_id)])
        return FileResponse(
            path,
            media_type="application/zip",
            filename=filename,
            headers={"Cache-Control": "no-store"},
            background=BackgroundTask(temporary.cleanup),
        )
