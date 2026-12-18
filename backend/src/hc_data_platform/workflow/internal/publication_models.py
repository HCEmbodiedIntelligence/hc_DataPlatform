"""Aligned-media, publication, export, reconciliation, and review contracts."""

from __future__ import annotations

from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from hc_data_platform.aligned_media.models import (
    AlignedMediaArtifactV1,
    AlignedMediaGenerationRequestV1,
    AlignmentStagingArtifactV1,
    EncodedAlignedMediaV1,
)
from hc_data_platform.alignment.models import (
    AlignedFragmentManifestV1 as StagedFragmentManifestV1,
)
from hc_data_platform.annotation.models import (
    AnnotationOperation,
    AnnotationRevision,
    TagSchemaStatus,
    TagSchemaVersion,
)
from hc_data_platform.capabilities.registry import VERSION_PATTERN
from hc_data_platform.lance_catalog.models import DatasetVersionRef
from hc_data_platform.publishing.models import (
    ExportFormatKey,
    ExportResultV1,
    PublishDatasetRequestV1,
    PublishedDatasetManifestV1,
)

from .base_models import AlignmentActivityInput


class AlignedMediaActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    organization_id: str = Field(min_length=1)
    region_code: str = Field(min_length=1)
    request: AlignedMediaGenerationRequestV1



class AlignedMediaActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    artifact: AlignedMediaArtifactV1



class PreparedAlignedMediaV1(BaseModel):
    """Private, version-independent media receipt shared across worker processes."""

    model_config = ConfigDict(frozen=True)
    input: AlignedMediaActivityInput
    encoded: EncodedAlignedMediaV1
    object_key: str | None = None
    content_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_receipt(self) -> PreparedAlignedMediaV1:
        if self.encoded.original_source is None and (
            not self.object_key or not self.content_sha256 or self.size_bytes < 1
        ):
            raise ValueError("prepared media requires a complete staging receipt")
        return self



class PreparedBundleCommitActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)
    alignment: AlignmentActivityInput
    staged_manifest: StagedFragmentManifestV1
    alignment_staging: AlignmentStagingArtifactV1
    expected_camera_ids: tuple[str, ...]
    prepared_media: tuple[PreparedAlignedMediaV1, ...]



class AlignedMediaCleanupActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    organization_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    region_code: str = Field(min_length=1)
    artifacts: tuple[AlignedMediaArtifactV1, ...] = Field(min_length=1)



class AlignedMediaCleanupActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    deleted_bytes: int = Field(ge=0)



class AlignmentStagingCleanupActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    organization_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    region_code: str = Field(min_length=1)
    staging: AlignmentStagingArtifactV1
    prepared_media: tuple[PreparedAlignedMediaV1, ...] = ()



class AlignmentStagingCleanupActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    deleted: bool = True



class PublishActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    request: PublishDatasetRequestV1



class PublishActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    manifest: PublishedDatasetManifestV1



class ExportImplementationInput(BaseModel):
    implementation_version: str | None = Field(default=None, pattern=VERSION_PATTERN)

    @model_serializer(mode="wrap")
    def omit_unfrozen_legacy_version(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        document: dict[str, Any] = handler(self)
        if self.implementation_version is None:
            document.pop("implementation_version", None)
        return document



class ExportActivityInput(ExportImplementationInput):
    model_config = ConfigDict(frozen=True)

    manifest: PublishedDatasetManifestV1
    format: ExportFormatKey
    attempt_id: str = Field(min_length=1)



class ExportActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    result: ExportResultV1



class ExportPreflightActivityInput(ExportImplementationInput):
    """Validate immutable source facts before export materialization."""

    model_config = ConfigDict(frozen=True)

    manifest: PublishedDatasetManifestV1
    format: ExportFormatKey



class ExportPreflightActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    row_count: int = Field(ge=0)



class ExportArtifactVerificationActivityInput(BaseModel):
    """Internal-only result used to re-read and verify a promoted artifact."""

    model_config = ConfigDict(frozen=True)

    result: ExportResultV1



class ExportArtifactVerificationActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    verified: bool = True



class CatalogReconciliationActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    project_id: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)



class CatalogReconciliationActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    repaired_versions: tuple[DatasetVersionRef, ...] = ()



class PublishReconciliationActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    request: PublishDatasetRequestV1



class PublishReconciliationActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    manifest: PublishedDatasetManifestV1



class PublishDatasetWorkflowInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    request: PublishDatasetRequestV1



class ExportWorkflowInput(ExportImplementationInput):
    model_config = ConfigDict(frozen=True)

    manifest: PublishedDatasetManifestV1
    format: ExportFormatKey
    attempt_id: str = Field(min_length=1)
    selection: dict[str, Any] | None = None



class CatalogReconciliationWorkflowInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    project_id: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)



class PublishReconciliationWorkflowInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    request: PublishDatasetRequestV1



class AnnotationReviewPreparationWorkflowInput(BaseModel):
    """Complete deterministic input for producing one reviewable annotation version."""

    model_config = ConfigDict(frozen=True)

    project_id: str = Field(min_length=1)
    submitted_by: str = Field(min_length=1)
    base_step_count: int | None = Field(default=None, gt=0)
    tag_schema: TagSchemaVersion
    revision: AnnotationRevision
    cumulative_operations: tuple[AnnotationOperation, ...]

    @model_validator(mode="after")
    def fixed_references_match(self) -> AnnotationReviewPreparationWorkflowInput:
        if self.tag_schema.project_id != self.project_id:
            raise ValueError("Tag Schema project_id must match workflow project_id")
        if self.tag_schema.status != TagSchemaStatus.PUBLISHED:
            raise ValueError("review preparation requires a published Tag Schema")
        if (
            self.revision.data_ref is not None
            and self.revision.data_ref.identity.project_id != self.project_id
        ):
            raise ValueError("revision Episode binding must match workflow project_id")
        if (
            self.revision.tag_schema_id,
            self.revision.tag_schema_version,
        ) != (self.tag_schema.schema_id, self.tag_schema.version):
            raise ValueError("revision must pin the supplied Tag Schema version")
        return self

