from __future__ import annotations

import hashlib
import inspect
import re
from collections.abc import Awaitable
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar

from fastapi import APIRouter, Header, Response
from pydantic import TypeAdapter

from hc_data_platform.capabilities.registry import ImplementationRef
from hc_data_platform.core.context import current_request_context
from hc_data_platform.core.errors import ProblemException, problem
from hc_data_platform.security.http import VerifiedAuth, authorize_scope
from hc_data_platform.workflow.models import (
    ExportWorkflowInput,
    JobRecord,
    JobStatus,
    WorkflowKind,
    workflow_id,
)
from hc_data_platform.workflow.names import EXPORT_WORKFLOW
from hc_data_platform.workflow.router import get_launcher
from hc_data_platform.workflow.service import InMemoryWorkflowLauncher, TemporalWorkflowLauncher

from .audit import ExportAuditRecorder, ExportDownloadAuditEvent, InMemoryExportAuditRecorder
from .contracts import LEGACY_EXPORT_VERSIONS
from .models import (
    ExportDatasetRequestV1,
    ExportDataStage,
    ExportDownloadAuthorizationV1,
    ExportEligibilityV1,
    ExportFormatCatalogV1,
    ExportFormatKey,
    ExportJobProgressV1,
    ExportJobResultV1,
    ExportJobStatus,
    ExportJobV1,
    ExportResultV1,
    PublishDatasetRequestV1,
    PublishedDatasetManifestV1,
    PublishPreflightReportV1,
    export_format_key,
)
from .service import DatasetPublisher, ExportCoordinator, select_export_rollouts

router = APIRouter(prefix="/api/v1/datasets", tags=["publishing"])

_publisher: DatasetPublisher | None = None
_export_coordinator: ExportCoordinator | None = None
_audit_recorder: ExportAuditRecorder = InMemoryExportAuditRecorder()
_T = TypeVar("_T")
_DOWNLOAD_TTL = timedelta(minutes=15)
_READY_LANCE_VERSION = re.compile(r"^version_lance_([1-9][0-9]*)$")
_NO_STORE_HEADERS = {
    "Cache-Control": {
        "description": "Response contains workflow state or a bearer capability.",
        "schema": {"type": "string", "const": "no-store"},
    }
}


def configure_dataset_publisher(publisher: DatasetPublisher) -> None:
    """Application composition hook for catalog, annotation and durable manifest adapters."""

    global _publisher
    _publisher = publisher


def configure_export_coordinator(coordinator: ExportCoordinator) -> None:
    """Application composition hook for native exporter and durable staging adapters."""

    global _export_coordinator
    _export_coordinator = coordinator


def _require_publisher() -> DatasetPublisher:
    if _publisher is None:
        raise RuntimeError("Dataset publisher is not configured")
    return _publisher


def _require_export_coordinator() -> ExportCoordinator:
    if _export_coordinator is None:
        raise RuntimeError("Export coordinator is not configured")
    return _export_coordinator


def configure_export_audit_recorder(recorder: ExportAuditRecorder) -> None:
    """Install the durable ledger used after each fresh export-download authorization."""

    global _audit_recorder
    _audit_recorder = recorder


async def _resolve(value: _T | Awaitable[_T]) -> _T:
    if inspect.isawaitable(value):
        return await value
    return value


def _selected_attempt(
    manifest: PublishedDatasetManifestV1,
    export_format: ExportFormatKey,
    idempotency_key: str,
) -> str:
    """Never put a caller-supplied idempotency value in Temporal/resource IDs."""

    return hashlib.sha256(
        f"{manifest.content_hash}:{export_format_key(export_format)}:{idempotency_key}".encode()
    ).hexdigest()[:32]


def _resource_id(
    manifest: PublishedDatasetManifestV1,
    export_format: ExportFormatKey,
    attempt_id: str,
) -> str:
    return "/".join(
        (
            manifest.dataset_id,
            manifest.dataset_version,
            export_format_key(export_format),
            attempt_id,
        )
    )


def _authorize_version_file(
    auth: VerifiedAuth, project_id: str, dataset_id: str, dataset_version: str, capability: str,
) -> None:
    # Legacy version labels (e.g. version_lance_1) repeat across datasets.
    org = current_request_context().organization_id
    resources = (f"dataset:{dataset_id}",)
    if ":" not in dataset_version:
        resources = (f"version:{dataset_id}:{dataset_version}", *resources)
    action = auth.resource_action(capability, resources, project_id, org)
    authorize_scope(auth, project_id, action, organization_id=org)


def _resolve_export_manifest(
    *,
    auth: VerifiedAuth,
    project_id: str,
    dataset_id: str,
    dataset_version: str,
    data_stage: ExportDataStage = ExportDataStage.ANNOTATED,
) -> PublishedDatasetManifestV1:
    if data_stage is ExportDataStage.DATASET:
        return _dataset_export_manifest(project_id, dataset_id, dataset_version)
    try:
        return _require_publisher().get(
            project_id=project_id,
            dataset_id=dataset_id,
            dataset_version=dataset_version,
        )
    except ProblemException as exc:
        if exc.problem.code != "DATASET_VERSION_NOT_FOUND":
            raise
        match = _READY_LANCE_VERSION.fullmatch(dataset_version)
        if match is None:
            raise
        authorize_scope(auth, project_id, "dataset_version.publish",
                        organization_id=current_request_context().organization_id)
        return _require_publisher().publish(
            PublishDatasetRequestV1(
                project_id=project_id,
                dataset_id=dataset_id,
                dataset_version=dataset_version,
                base_lance_version=match.group(1),
            )
        )


def _dataset_export_manifest(
    project_id: str, dataset_id: str, dataset_version: str
) -> PublishedDatasetManifestV1:
    match = _READY_LANCE_VERSION.fullmatch(dataset_version)
    base_lance_version = (
        match.group(1)
        if match
        else _require_publisher().get(
            project_id=project_id, dataset_id=dataset_id, dataset_version=dataset_version
        ).base_lance_version
    )
    return _require_publisher().dataset_export_manifest(
        PublishDatasetRequestV1(
            project_id=project_id,
            dataset_id=dataset_id,
            dataset_version=dataset_version,
            base_lance_version=base_lance_version,
        )
    )


def _frozen_dataset_manifest(
    selection: dict[str, Any], project_id: str, dataset_id: str, dataset_version: str,
) -> PublishedDatasetManifestV1:
    manifest = PublishedDatasetManifestV1.model_validate(selection["frozen_manifest"])
    if (
        manifest.project_id,
        manifest.dataset_id,
        manifest.dataset_version,
        manifest.data_stage,
    ) != (
        project_id,
        dataset_id,
        dataset_version,
        ExportDataStage.DATASET,
    ) or manifest.content_hash != selection["content_hash"]:
        raise problem(
            status=409,
            code="EXPORT_SELECTION_CHANGED",
            title="Export selection changed",
            detail="The frozen snapshot does not match the original export selection.",
        )
    return manifest


def _export_job_not_found() -> Exception:
    return problem(
        status=404,
        code="EXPORT_JOB_NOT_FOUND",
        title="Export job not found",
        detail="No export job exists for the requested dataset version.",
    )


def _result_from_job(record: JobRecord) -> ExportResultV1 | None:
    payload = record.result
    if not isinstance(payload, dict):
        return None
    raw = payload.get("export")
    if not isinstance(raw, dict):
        return None
    try:
        return ExportResultV1.model_validate(raw)
    except ValueError as exc:
        raise problem(
            status=409,
            code="EXPORT_JOB_RESULT_INVALID",
            title="Export job result is invalid",
            detail="The durable export result cannot be used for download authorization.",
        ) from exc


def _export_job(
    record: JobRecord,
    *,
    dataset_id: str,
    dataset_version: str,
) -> ExportJobV1:
    prefix = f"{dataset_id}/{dataset_version}/"
    if record.job_type != EXPORT_WORKFLOW or not record.resource_id.startswith(prefix):
        raise _export_job_not_found()
    parts = record.resource_id.removeprefix(prefix).split("/", maxsplit=1)
    if len(parts) != 2:
        raise _export_job_not_found()
    try:
        export_format: ExportFormatKey = TypeAdapter(ExportFormatKey).validate_python(parts[0])
    except ValueError as exc:
        raise _export_job_not_found() from exc
    status = {
        JobStatus.PENDING: ExportJobStatus.PENDING,
        JobStatus.RUNNING: ExportJobStatus.RUNNING,
        JobStatus.SUCCEEDED: ExportJobStatus.SUCCEEDED,
        JobStatus.CANCELLED: ExportJobStatus.CANCELLED,
        JobStatus.TECHNICAL_FAILED: ExportJobStatus.FAILED,
        JobStatus.QUALITY_RISK: ExportJobStatus.FAILED,
        JobStatus.QUALITY_REJECTED: ExportJobStatus.FAILED,
    }[record.status]
    result = _result_from_job(record)
    if result is not None and (
        result.project_id != record.project_id
        or result.dataset_id != dataset_id
        or result.dataset_version != dataset_version
        or result.format != export_format
        or result.attempt_id != parts[1]
    ):
        raise problem(
            status=409,
            code="EXPORT_JOB_RESULT_SCOPE_MISMATCH",
            title="Export job result scope mismatch",
            detail="The durable export result does not match this dataset version.",
        )
    return ExportJobV1(
        job_id=record.job_id,
        project_id=record.project_id,
        dataset_id=dataset_id,
        dataset_version=dataset_version,
        format=export_format,
        attempt_id=parts[1],
        status=status,
        stage=record.stage,
        progress=_export_progress(record),
        cancellation_requested=record.cancellation_requested,
        result=(
            None
            if result is None
            else ExportJobResultV1.model_validate(
                result.model_dump(exclude={"artifact_uri", "download_uri"})
            )
        ),
        error_code=record.error_code,
        error_message=record.error_message,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def _export_progress(record: JobRecord) -> ExportJobProgressV1:
    """Project only durable Temporal phases; never invent a byte-level estimate."""

    if record.status is JobStatus.SUCCEEDED:
        return ExportJobProgressV1(phase="completed", completed_phases=3, total_phases=3)
    completed, phase = {
        "pending": (0, "queued"),
        "starting": (0, "queued"),
        "preflight": (0, "preflight"),
        "materializing": (1, "materializing"),
        "verifying_artifact": (2, "verifying_artifact"),
    }.get(record.stage, (0, record.stage))
    return ExportJobProgressV1(
        phase=phase,
        completed_phases=completed,
        total_phases=3,
    )


async def _launch_export(
    manifest: PublishedDatasetManifestV1,
    *,
    export_format: ExportFormatKey,
    attempt_id: str,
    selection: dict[str, Any] | None = None,
    implementation_version: str | None = None,
) -> JobRecord:
    implementation = _require_export_coordinator().implementation(
        export_format, implementation_version
    )
    frozen = {
        "export_implementation": {"key": implementation.key, "version": implementation.version}
    }
    if selection is not None:
        frozen["export_selection"] = selection
    resource_id = _resource_id(manifest, export_format, attempt_id)
    identifier = workflow_id(WorkflowKind.EXPORT, manifest.project_id, resource_id)
    launcher = get_launcher()
    if isinstance(launcher, TemporalWorkflowLauncher):
        return await launcher.start(
            workflow_name=EXPORT_WORKFLOW,
            workflow_input=ExportWorkflowInput(
                manifest=manifest,
                format=export_format,
                attempt_id=attempt_id,
                selection=selection,
                implementation_version=implementation.version,
            ),
            workflow_id=identifier,
            job_type=EXPORT_WORKFLOW,
            project_id=manifest.project_id,
            resource_id=resource_id,
        )
    if not isinstance(launcher, InMemoryWorkflowLauncher):
        raise RuntimeError("configured workflow launcher does not support export execution")
    return launcher.start(
        workflow_id=identifier,
        job_type=EXPORT_WORKFLOW,
        project_id=manifest.project_id,
        resource_id=resource_id,
        initial_result=frozen,
        runner=lambda: {
            "export": _require_export_coordinator().export(
                manifest,
                format=export_format,
                attempt_id=attempt_id,
                implementation_version=implementation.version,
            ).model_dump(mode="json")
        },
    )


@router.get(
    "/export-formats",
    operation_id="getExportFormats",
    response_model=ExportFormatCatalogV1,
    responses={200: {"headers": _NO_STORE_HEADERS}},
)
def get_export_formats(
    project_id: str, auth: VerifiedAuth, response: Response
) -> ExportFormatCatalogV1:
    authorize_scope(auth, project_id, "export.read")
    response.headers["Cache-Control"] = "no-store"
    return _require_export_coordinator().formats()


@router.get(
    "/{dataset_id}/versions/{dataset_version}/export-eligibility",
    operation_id="getDatasetExportEligibility",
    response_model=ExportEligibilityV1,
    responses={200: {"headers": _NO_STORE_HEADERS}},
)
def get_export_eligibility(
    dataset_id: str,
    dataset_version: str,
    project_id: str,
    auth: VerifiedAuth,
    response: Response,
    data_stage: ExportDataStage = ExportDataStage.ANNOTATED,
    region_code: str | None = Header(default=None, alias="X-Region-Code"),
) -> ExportEligibilityV1:
    """Read export eligibility using the same frozen scope as export creation."""
    from hc_data_platform.dataset_registry.router import get_dataset_page_service

    authorize_scope(auth, project_id, "export.read", region_code=region_code)
    context = current_request_context()
    bindings = get_dataset_page_service().export_episode_bindings(
        auth=auth,
        organization_id=context.organization_id or "",
        project_id=project_id,
        region_code=context.region_code or "",
        dataset_id=dataset_id,
        version_id=dataset_version,
    )
    if data_stage is ExportDataStage.DATASET:
        eligible = {
            item.rollout_id
            for item in _dataset_export_manifest(project_id, dataset_id, dataset_version).rollouts
        }
        response.headers["Cache-Control"] = "no-store"
        return ExportEligibilityV1(
            project_id=project_id,
            dataset_id=dataset_id,
            dataset_version=dataset_version,
            data_stage=data_stage,
            eligible_episode_ids=tuple(
                sorted(
                    episode_id
                    for episode_id, rollout_id in bindings.items()
                    if rollout_id in eligible
                )
            ),
        )
    try:
        rollouts = _require_publisher().get(
            project_id=project_id, dataset_id=dataset_id, dataset_version=dataset_version
        ).rollouts
    except ProblemException as exc:
        if exc.problem.code != "DATASET_VERSION_NOT_FOUND":
            raise
        match = _READY_LANCE_VERSION.fullmatch(dataset_version)
        if match is None:
            raise
        # Reading the selection list must never publish/freeze an annotation snapshot.
        rollouts = _require_publisher().preflight(
            PublishDatasetRequestV1(
                project_id=project_id,
                dataset_id=dataset_id,
                dataset_version=dataset_version,
                base_lance_version=match.group(1),
            )
        ).eligible_rollouts
    eligible = {rollout.rollout_id for rollout in rollouts}
    response.headers["Cache-Control"] = "no-store"
    return ExportEligibilityV1(
        project_id=project_id,
        dataset_id=dataset_id,
        dataset_version=dataset_version,
        eligible_episode_ids=tuple(
            sorted(
                episode_id for episode_id, rollout_id in bindings.items() if rollout_id in eligible
            )
        ),
    )


@router.post("/publication-preflight", response_model=PublishPreflightReportV1)
def publication_preflight(
    request: PublishDatasetRequestV1,
    auth: VerifiedAuth,
    region_code: str | None = Header(default=None, alias="X-Region-Code"),
) -> PublishPreflightReportV1:
    authorize_scope(
        auth,
        request.project_id,
        "dataset_version.publish",
        region_code=region_code,
    )
    return _require_publisher().preflight(request)


@router.post("/publications", response_model=PublishedDatasetManifestV1, status_code=201)
def publish_dataset(
    request: PublishDatasetRequestV1,
    auth: VerifiedAuth,
    region_code: str | None = Header(default=None, alias="X-Region-Code"),
) -> PublishedDatasetManifestV1:
    authorize_scope(
        auth,
        request.project_id,
        "dataset_version.publish",
        region_code=region_code,
    )
    return _require_publisher().publish(request)


@router.get(
    "/{dataset_id}/versions/{dataset_version}",
    response_model=PublishedDatasetManifestV1,
)
def get_dataset_version(
    dataset_id: str,
    dataset_version: str,
    project_id: str,
    auth: VerifiedAuth,
) -> PublishedDatasetManifestV1:
    _authorize_version_file(auth, project_id, dataset_id, dataset_version, "dataset_version.download_manifest")
    return _require_publisher().get(
        project_id=project_id,
        dataset_id=dataset_id,
        dataset_version=dataset_version,
    )


@router.post(
    "/{dataset_id}/versions/{dataset_version}/exports",
    response_model=ExportJobV1,
    status_code=202,
    responses={
        202: {
            "headers": {
                **_NO_STORE_HEADERS,
                "Location": {
                    "description": "Canonical export-job status resource.",
                    "schema": {"type": "string", "minLength": 1},
                },
            }
        }
    },
)
async def export_dataset_version(
    dataset_id: str,
    dataset_version: str,
    request: ExportDatasetRequestV1,
    auth: VerifiedAuth,
    response: Response,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=255),
    region_code: str | None = Header(default=None, alias="X-Region-Code"),
) -> ExportJobV1:
    authorize_scope(
        auth,
        request.project_id,
        "export.create",
        region_code=region_code,
        organization_id=current_request_context().organization_id,
    )
    rollout_ids = None
    selection: dict[str, Any] | None = None
    if request.episode_ids is not None:
        from hc_data_platform.dataset_registry.router import get_dataset_page_service

        context = current_request_context()
        rollout_ids = get_dataset_page_service().export_rollout_ids(
            auth=auth,
            organization_id=context.organization_id or "",
            project_id=request.project_id,
            region_code=context.region_code or "",
            dataset_id=dataset_id,
            version_id=dataset_version,
            episode_ids=request.episode_ids,
        )
    manifest = _resolve_export_manifest(
        auth=auth,
        project_id=request.project_id,
        dataset_id=dataset_id,
        dataset_version=dataset_version,
        data_stage=request.data_stage,
    )
    if rollout_ids is not None and request.episode_ids is not None:
        manifest = select_export_rollouts(manifest, rollout_ids)
        selection = {
            "episode_ids": sorted(set(request.episode_ids)),
            "rollout_ids": list(rollout_ids),
            "content_hash": manifest.content_hash,
        }
    if request.data_stage is ExportDataStage.DATASET:
        if not manifest.rollouts:
            raise problem(
                status=422,
                code="NO_ELIGIBLE_ROLLOUTS",
                title="No dataset rows ready",
                detail="No processed Episodes are available in the selected snapshot.",
            )
        selection = {
            **(selection or {}),
            "data_stage": request.data_stage.value,
            "frozen_manifest": manifest.model_dump(mode="json"),
            "content_hash": manifest.content_hash,
        }
    attempt_id = _selected_attempt(manifest, request.format, idempotency_key)
    if selection is not None:
        attempt_id = f"episodes-{attempt_id}"
    job = await _launch_export(
        manifest,
        export_format=request.format,
        attempt_id=attempt_id,
        selection=selection,
        implementation_version=request.implementation_version,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Location"] = (
        f"/api/v1/datasets/{dataset_id}/versions/{dataset_version}/exports/{job.job_id}"
    )
    return _export_job(job, dataset_id=dataset_id, dataset_version=dataset_version)


@router.get(
    "/{dataset_id}/versions/{dataset_version}/exports/{job_id}",
    response_model=ExportJobV1,
    responses={200: {"headers": _NO_STORE_HEADERS}},
)
async def get_export_job(
    dataset_id: str,
    dataset_version: str,
    job_id: str,
    project_id: str,
    auth: VerifiedAuth,
    response: Response,
) -> ExportJobV1:
    authorize_scope(auth, project_id, "export.read", organization_id=current_request_context().organization_id)
    job = await _resolve(get_launcher().get(job_id))
    if job.project_id != project_id:
        raise _export_job_not_found()
    response.headers["Cache-Control"] = "no-store"
    return _export_job(job, dataset_id=dataset_id, dataset_version=dataset_version)


@router.post(
    "/{dataset_id}/versions/{dataset_version}/exports/{job_id}:cancel",
    response_model=ExportJobV1,
    responses={200: {"headers": _NO_STORE_HEADERS}},
)
async def cancel_export_job(
    dataset_id: str,
    dataset_version: str,
    job_id: str,
    project_id: str,
    auth: VerifiedAuth,
    response: Response,
) -> ExportJobV1:
    authorize_scope(auth, project_id, "export.create", organization_id=current_request_context().organization_id)
    existing = await _resolve(get_launcher().get(job_id))
    if existing.project_id != project_id:
        raise _export_job_not_found()
    _export_job(existing, dataset_id=dataset_id, dataset_version=dataset_version)
    cancelled = await _resolve(get_launcher().cancel(job_id))
    response.headers["Cache-Control"] = "no-store"
    return _export_job(cancelled, dataset_id=dataset_id, dataset_version=dataset_version)


@router.post(
    "/{dataset_id}/versions/{dataset_version}/exports/{job_id}:retry",
    response_model=ExportJobV1,
    status_code=202,
    responses={202: {"headers": _NO_STORE_HEADERS}},
)
async def retry_export_job(
    dataset_id: str,
    dataset_version: str,
    job_id: str,
    project_id: str,
    auth: VerifiedAuth,
    response: Response,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=255),
) -> ExportJobV1:
    authorize_scope(auth, project_id, "export.create", organization_id=current_request_context().organization_id)
    existing = await _resolve(get_launcher().get(job_id))
    if existing.project_id != project_id:
        raise _export_job_not_found()
    previous = _export_job(existing, dataset_id=dataset_id, dataset_version=dataset_version)
    if previous.status not in {ExportJobStatus.FAILED, ExportJobStatus.CANCELLED}:
        raise problem(
            status=409,
            code="EXPORT_RETRY_NOT_ALLOWED",
            title="Export retry is not allowed",
            detail="Only failed or cancelled export jobs can be retried.",
        )
    selection = (existing.result or {}).get("export_selection")
    if selection is not None and selection.get("data_stage") == ExportDataStage.DATASET.value:
        manifest = _frozen_dataset_manifest(selection, project_id, dataset_id, dataset_version)
    else:
        manifest = _require_publisher().get(
            project_id=project_id,
            dataset_id=dataset_id,
            dataset_version=dataset_version,
        )
    if previous.attempt_id.startswith("episodes-") and selection is None:
        raise problem(
            status=409,
            code="EXPORT_SELECTION_UNAVAILABLE",
            title="Export selection is unavailable",
            detail="Reload the original job before retrying its Episode selection.",
        )
    if selection is not None and manifest.data_stage is ExportDataStage.ANNOTATED:
        manifest = select_export_rollouts(manifest, tuple(selection["rollout_ids"]))
        if manifest.content_hash != selection["content_hash"]:
            raise problem(
                status=409,
                code="EXPORT_SELECTION_CHANGED",
                title="Export selection changed",
                detail="The frozen export selection is invalid.",
            )
    ref = (existing.result or {}).get("export_implementation")
    if ref is None:
        version = LEGACY_EXPORT_VERSIONS.get(export_format_key(previous.format))
        if version is None:
            raise problem(
                status=409,
                code="EXPORT_IMPLEMENTATION_UNAVAILABLE",
                title="Export implementation is unavailable",
                detail="The original job has no frozen implementation version.",
            )
    else:
        if not isinstance(ref, dict) or ref.get("key") != export_format_key(previous.format):
            raise problem(
                status=409,
                code="EXPORT_IMPLEMENTATION_CHANGED",
                title="Export implementation changed",
                detail="The frozen implementation does not match the original format.",
            )
        try:
            version = ImplementationRef(ref["key"], ref["version"]).version
        except (KeyError, TypeError, ValueError) as exc:
            raise problem(
                status=409,
                code="EXPORT_IMPLEMENTATION_CHANGED",
                title="Export implementation changed",
                detail="The frozen implementation identity is invalid.",
            ) from exc
    retry_attempt = hashlib.sha256(
        f"{manifest.content_hash}:{export_format_key(previous.format)}:retry:{idempotency_key}".encode()
    ).hexdigest()[:32]
    if selection is not None:
        retry_attempt = f"episodes-{retry_attempt}"
    job = await _launch_export(
        manifest,
        export_format=previous.format,
        attempt_id=retry_attempt,
        selection=selection,
        implementation_version=version,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Location"] = (
        f"/api/v1/datasets/{dataset_id}/versions/{dataset_version}/exports/{job.job_id}"
    )
    return _export_job(job, dataset_id=dataset_id, dataset_version=dataset_version)


@router.get(
    "/{dataset_id}/versions/{dataset_version}/exports/{job_id}/download",
    response_model=ExportDownloadAuthorizationV1,
    responses={200: {"headers": _NO_STORE_HEADERS}},
)
async def authorize_export_download(
    dataset_id: str,
    dataset_version: str,
    job_id: str,
    project_id: str,
    auth: VerifiedAuth,
    response: Response,
) -> ExportDownloadAuthorizationV1:
    _authorize_version_file(auth, project_id, dataset_id, dataset_version, "export.download")
    job = await _resolve(get_launcher().get(job_id))
    if job.project_id != project_id:
        raise _export_job_not_found()
    export_job = _export_job(job, dataset_id=dataset_id, dataset_version=dataset_version)
    if export_job.status is not ExportJobStatus.SUCCEEDED:
        raise problem(
            status=409,
            code="EXPORT_NOT_READY_FOR_DOWNLOAD",
            title="Export is not ready for download",
            detail="Only a successfully completed export can receive a download authorization.",
        )
    internal_result = _result_from_job(job)
    if internal_result is None:
        raise problem(
            status=409,
            code="EXPORT_RESULT_MISSING",
            title="Export result is missing",
            detail="The completed export has no result available for download.",
        )
    selection = (job.result or {}).get("export_selection")
    if isinstance(selection, dict) and selection.get("data_stage") == ExportDataStage.DATASET.value:
        frozen = _frozen_dataset_manifest(selection, project_id, dataset_id, dataset_version)
        if frozen.content_hash != internal_result.manifest_content_hash:
            raise problem(status=409, code="EXPORT_SELECTION_CHANGED", title="Export selection changed",
                          detail="The completed artifact does not match the selected dataset snapshot.")
    else:
        _require_publisher().get(project_id=project_id, dataset_id=dataset_id, dataset_version=dataset_version)
    download_url = _require_export_coordinator().authorize_download(internal_result)
    context = current_request_context()
    _audit_recorder.append_download_authorization(
        ExportDownloadAuditEvent(
            project_id=project_id,
            region_code=context.region_code,
            actor_id=auth.subject_id,
            request_id=context.request_id,
            job_id=job_id,
            dataset_id=dataset_id,
            dataset_version=dataset_version,
            export_format=export_format_key(export_job.format),
            artifact_content_hash=internal_result.artifact_content_hash,
        )
    )
    response.headers["Cache-Control"] = "no-store"
    return ExportDownloadAuthorizationV1(
        job_id=job_id,
        format=export_job.format,
        download_url=download_url,
        expires_at=datetime.now(timezone.utc) + _DOWNLOAD_TTL,
        artifact_content_hash=internal_result.artifact_content_hash,
        media_type=internal_result.media_type,
    )
