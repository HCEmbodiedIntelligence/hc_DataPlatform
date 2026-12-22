"""Shared dependency wiring, parameter types, and request models for annotation router."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from hc_data_platform.core.context import select_request_scope
from hc_data_platform.core.errors import ProblemDetails, problem
from typing import Protocol
from hc_data_platform.ingest.models import ManifestDiscoveryV1
from hc_data_platform.security import AuthContext, ScopeGuard

from ..auto_jobs import (
    AutoAnnotationInputSelection,
    AutoAnnotationJobService,
)
from ..delivery import AnnotationDeliveryService
from ..models import (
    AnnotationOperation,
    AnnotationStatus,
    AnnotationTag,
    AnnotationTask,
    ReviewDecision,
    SubmissionKind,
    TagSchemaDocument,
    TagSchemaTarget,
)
from ..ports import AutoAnnotationProvider
from ..revision_files import AnnotationRevisionFileService
from ..service import AnnotationService, DisabledAutoAnnotationProvider, InMemoryAnnotationService

_service: AnnotationService = InMemoryAnnotationService()
_auto_provider: AutoAnnotationProvider = DisabledAutoAnnotationProvider()
_auto_jobs: AutoAnnotationJobService | None = None
_revision_files: AnnotationRevisionFileService | None = None
_deliveries: AnnotationDeliveryService | None = None


def configure_annotation(
    service: AnnotationService,
    *,
    auto_provider: AutoAnnotationProvider | None = None,
    auto_jobs: AutoAnnotationJobService | None = None,
    revision_files: AnnotationRevisionFileService | None = None,
    deliveries: AnnotationDeliveryService | None = None,
) -> None:
    """Application composition hook for PostgreSQL, BE-02 auth, and feature providers."""

    global _auto_jobs, _auto_provider, _service, _revision_files, _deliveries
    _service = service
    _auto_provider = auto_provider or DisabledAutoAnnotationProvider()
    _auto_jobs = auto_jobs
    _revision_files = revision_files
    _deliveries = deliveries


def get_annotation_service() -> AnnotationService:
    return _service


def get_revision_file_service() -> AnnotationRevisionFileService:
    if _revision_files is None:
        raise problem(
            status=503,
            code="ANNOTATION_FILES_UNAVAILABLE",
            title="Annotation files unavailable",
            detail="The revision file service is not configured.",
        )
    return _revision_files


def get_annotation_delivery_service() -> AnnotationDeliveryService:
    if _deliveries is None:
        raise problem(
            status=503,
            code="ANNOTATION_DELIVERY_UNAVAILABLE",
            title="Annotation delivery unavailable",
            detail="The delivery service is not configured.",
        )
    return _deliveries


def get_auto_annotation_job_service() -> AutoAnnotationJobService:
    if _auto_jobs is None:
        raise problem(
            status=503,
            code="AUTO_ANNOTATION_PROVIDER_UNAVAILABLE",
            title="Automatic annotation provider unavailable",
            detail="No automatic annotation provider is configured for this deployment.",
        )
    return _auto_jobs


async def get_annotation_auth(request: Request) -> AuthContext:
    """Consume the verified BE-02 context installed by authentication middleware."""

    auth = getattr(request.state, "auth_context", None)
    if not isinstance(auth, AuthContext):
        raise problem(
            status=401,
            code="AUTHENTICATION_REQUIRED",
            title="Authentication required",
            detail="A verified BE-02 authentication context is required.",
        )
    path_project = request.path_params.get("project_id")
    header_project = request.headers.get("X-Project-ID")
    if path_project is not None and header_project is not None and path_project != header_project:
        raise problem(
            status=400,
            code="PROJECT_SCOPE_MISMATCH",
            title="Project scope mismatch",
            detail="X-Project-ID must match the project selected by the request path.",
        )
    project_id = path_project or header_project
    if project_id is None:
        raise problem(
            status=400,
            code="PROJECT_SCOPE_REQUIRED",
            title="Project scope required",
            detail="X-Project-ID is required for annotation task routes without a project path.",
        )
    path_region = request.path_params.get("region_code")
    header_region = request.headers.get("X-Region-Code")
    if path_region is not None and header_region is not None and path_region != header_region:
        raise problem(
            status=400,
            code="REGION_SCOPE_MISMATCH",
            title="Region scope mismatch",
            detail="X-Region-Code must match the region selected by the request path.",
        )
    region_code = path_region or header_region
    if (
        "/annotation-tasks" in request.url.path
        or "/approved-annotation" in request.url.path
        or "/annotations/revisions" in request.url.path
    ) and header_region is None:
        raise problem(
            status=400,
            code="REGION_SCOPE_REQUIRED",
            title="Region scope required",
            detail="X-Region-Code is required for annotation task resources.",
        )
    ScopeGuard.require(auth, project_id, region_code)
    select_request_scope(project_id, region_code)
    return auth


ServiceDependency = Annotated[AnnotationService, Depends(get_annotation_service)]
class ManifestDiscoveryReader(Protocol):
    def find(
        self, *, project_id: str, region_code: str, rollout_id: str
    ) -> ManifestDiscoveryV1 | None: ...


class _EmptyManifestDiscovery:
    def find(
        self, *, project_id: str, region_code: str, rollout_id: str
    ) -> ManifestDiscoveryV1 | None:
        del project_id, region_code, rollout_id
        return None


_configured_manifest_discovery: ManifestDiscoveryReader | None = None


def configure_manifest_discovery(reader: ManifestDiscoveryReader | None) -> None:
    global _configured_manifest_discovery
    _configured_manifest_discovery = reader


def get_manifest_discovery() -> ManifestDiscoveryReader:
    if _configured_manifest_discovery is not None:
        return _configured_manifest_discovery
    return _EmptyManifestDiscovery()


ManifestDiscoveryDependency = Annotated[ManifestDiscoveryReader, Depends(get_manifest_discovery)]
AuthDependency = Annotated[AuthContext, Depends(get_annotation_auth)]
AutoJobDependency = Annotated[
    AutoAnnotationJobService,
    Depends(get_auto_annotation_job_service),
]
IfMatch = Annotated[str, Header(alias="If-Match", min_length=1)]
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=256)]
StatusQuery = Annotated[AnnotationStatus | None, Query()]
RevisionQuery = Annotated[int | None, Query(ge=0)]
RevisionThreadAfter = Annotated[str | None, Query(max_length=16_384)]
RevisionThreadLimit = Annotated[int, Query(ge=1, le=100)]
RevisionFileDependency = Annotated[
    AnnotationRevisionFileService, Depends(get_revision_file_service)
]
_FILE_ERRORS = {
    code: {"model": ProblemDetails, "description": description}
    for code, description in {
        401: "Verified authentication required",
        403: "Organization/project/region or action capability denied",
        404: "Task or immutable revision unavailable in the selected scope",
        409: (
            "File not ready, integrity mismatch, generation conflict "
            "or explicit review selection required"
        ),
        503: "File service or object store unavailable",
    }.items()
}


class RequestRevisionFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_generation: int = Field(ge=0)


DeliveryDependency = Annotated[AnnotationDeliveryService, Depends(get_annotation_delivery_service)]
_DELIVERY_ERRORS = {
    **_FILE_ERRORS,
    422: {
        "model": ProblemDetails,
        "description": "Invalid track selection; overlap errors identify annotation IDs",
    },
}



class SaveDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=0)
    client_mutation_id: str = Field(min_length=1, max_length=256)
    tags: tuple[AnnotationTag, ...] | None = None
    episode_outcome: Literal["success", "fail"] | None = None
    operations: tuple[AnnotationOperation, ...]


class RestoreRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_revision: int = Field(ge=0)
    expected_revision: int = Field(ge=0)
    client_mutation_id: str = Field(min_length=1, max_length=256)


class SubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=0)
    submission_kind: SubmissionKind = SubmissionKind.ANNOTATION
    reason: str = Field(default="", max_length=2000)


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=0)
    submission_id: str | None = Field(default=None, min_length=1)
    decision: ReviewDecision
    comment: str = Field(default="", max_length=10000)


class AutoAnnotationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=0)
    provider: str | None = Field(default=None, min_length=1, max_length=128)
    model: str | None = Field(default=None, min_length=1, max_length=256)
    input_selection: AutoAnnotationInputSelection = Field(
        default_factory=AutoAnnotationInputSelection
    )


class ApplyAutoAnnotationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=0)
    tags: tuple[AnnotationTag, ...] | None = None
    operations: tuple[AnnotationOperation, ...] | None = None


class CreateTagSchemaVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_id: str | None = Field(default=None, min_length=1, max_length=256)
    version: int | None = Field(default=None, ge=1)
    name: str = Field(min_length=1, max_length=256)
    document: TagSchemaDocument
    compatible_targets: tuple[TagSchemaTarget, ...] = ()


def _etag(response: Response, task: AnnotationTask) -> None:
    response.headers["ETag"] = task.etag


def _no_store(response: Response) -> None:
    """Keep mutable, tenant-scoped annotation evidence out of HTTP caches."""

    response.headers["Cache-Control"] = "no-store"


def _request_id(request: Request, *, default: str = "annotation-auto-job") -> str:
    # Production middleware writes its normalized correlation id on the
    # request. Do not read a context-var here: lightweight router tests and
    # background-adjacent calls can retain an unrelated ambient context.
    request_id = getattr(request.state, "request_id", None)
    if isinstance(request_id, str) and request_id:
        return request_id
    return request.headers.get("X-Request-ID", default)
