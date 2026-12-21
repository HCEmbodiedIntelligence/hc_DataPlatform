"""Minimal Pydantic and enum contracts retained for Temporal workflow determinism."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from hc_data_platform.capabilities.registry import KEY_PATTERN, VERSION_PATTERN

SHA256_PATTERN = r"^[0-9a-f]{64}$"
LEROBOT_EXPORT_REVISION = "lerobot-materialized-v4-holobrain"
LEGACY_LEROBOT_EXPORT_REVISION = "lerobot-legacy-v3"
LEGACY_EXPORT_VERSIONS: dict[str, str] = {
    "lance_snapshot": "lance-snapshot/v1",
    "lerobot_v3": LEROBOT_EXPORT_REVISION,
}


class QualityStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    PASS = "PASS"
    RISK = "RISK"
    REJECT = "REJECT"


class DerivedStatus(str, Enum):
    PENDING = "PENDING"
    CONVERTING = "CONVERTING"
    STAGED = "STAGED"
    COMMITTING = "COMMITTING"
    DERIVED_READY = "DERIVED_READY"
    FAILED = "FAILED"


class DatasetVersionStatus(str, Enum):
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"


class ExportFormat(str, Enum):
    """Phase-one export formats.

    HDF5 and standalone Parquet are intentionally absent.  LeRobot v3 uses
    Parquet internally as required by its native on-disk contract.
    """

    LANCE_SNAPSHOT = "lance_snapshot"
    LEROBOT_V3 = "lerobot_v3"


EXPORT_FORMAT_PATTERN = KEY_PATTERN


def export_format_key(value: str) -> str:
    return value.value if isinstance(value, ExportFormat) else value


def _known_format(value: str) -> str:
    # Preserve old enum identities for existing in-process consumers and histories.
    try:
        return ExportFormat(value)
    except ValueError:
        return value


ExportFormatKey = Annotated[
    ExportFormat | Annotated[str, Field(pattern=EXPORT_FORMAT_PATTERN)],
    AfterValidator(_known_format),
]


class ExportFormatOptionV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    format: ExportFormatKey
    implementation_version: str
    display_name: str
    description: str
    required_inputs: tuple[str, ...]
    available: bool
    missing_inputs: tuple[str, ...] = ()


class ExportFormatCatalogV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    items: tuple[ExportFormatOptionV1, ...]


class ExportJobStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class ExportDataStage(str, Enum):
    ANNOTATED = "annotated"
    DATASET = "dataset"


class StepRangeV1(BaseModel):
    """A half-open logical step range ``[start_step, end_step)``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start_step: int = Field(ge=0)
    end_step: int = Field(gt=0)

    @model_validator(mode="after")
    def validate_order(self) -> StepRangeV1:
        if self.end_step <= self.start_step:
            raise ValueError("end_step must be greater than start_step")
        return self


class CatalogRolloutSnapshotV1(BaseModel):
    """Immutable catalog and readiness facts for one rollout."""

    model_config = ConfigDict(frozen=True)

    rollout_id: str = Field(min_length=1)
    source_mcap_sha256: str = Field(pattern=SHA256_PATTERN)
    total_steps: int = Field(gt=0)
    quality_status: QualityStatus
    derived_status: DerivedStatus
    quality_profile_version: str = Field(min_length=1)
    alignment_profile_version: str = Field(default="alignment-default", min_length=1)
    alignment_frequency_hz: int = Field(default=30, gt=0)
    converter_version: str = Field(min_length=1)


class ApprovedAnnotationSnapshotV1(BaseModel):
    """The exact currently-approved annotation revision consumed by publication."""

    model_config = ConfigDict(frozen=True)

    rollout_id: str = Field(min_length=1)
    annotation_revision: int = Field(ge=0)
    annotation_task_id: str | None = None
    annotation_submission_id: str | None = None
    excluded_step_ranges: tuple[StepRangeV1, ...] = ()


class PublishDatasetRequestV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    project_id: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)
    dataset_version: str = Field(
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$",
    )
    base_lance_version: str = Field(min_length=1)


class PublishedRolloutV1(BaseModel):
    """Complete frozen training lineage for one eligible rollout."""

    model_config = ConfigDict(frozen=True)

    rollout_id: str = Field(min_length=1)
    source_mcap_sha256: str = Field(pattern=SHA256_PATTERN)
    base_lance_version: str = Field(min_length=1)
    annotation_revision: int | None = Field(ge=0)
    annotation_task_id: str | None = None
    annotation_submission_id: str | None = None
    quality_profile_version: str = Field(min_length=1)
    alignment_profile_version: str = Field(min_length=1)
    alignment_frequency_hz: int = Field(gt=0)
    converter_version: str = Field(min_length=1)
    total_steps: int = Field(gt=0)
    included_step_ranges: tuple[StepRangeV1, ...]
    excluded_step_ranges: tuple[StepRangeV1, ...] = ()


class ExcludedRolloutV1(BaseModel):
    model_config = ConfigDict(frozen=True)

    rollout_id: str
    reasons: tuple[str, ...]
    quality_status: QualityStatus
    derived_status: DerivedStatus


class PublishPreflightReportV1(BaseModel):
    model_config = ConfigDict(frozen=True)

    project_id: str
    dataset_id: str
    dataset_version: str
    eligible_rollouts: tuple[PublishedRolloutV1, ...] = ()
    excluded_rollouts: tuple[ExcludedRolloutV1, ...] = ()


class PublicationAssetV1(BaseModel):
    model_config = ConfigDict(frozen=True)

    uri: str = Field(min_length=1)
    media_type: str = Field(min_length=1)
    content_sha256: str = Field(pattern=SHA256_PATTERN)
    size_bytes: int = Field(ge=0)


class PublishedDatasetManifestV1(BaseModel):
    model_config = ConfigDict(frozen=True)

    schema_version: str = "published-dataset-manifest/v1"
    data_stage: ExportDataStage = ExportDataStage.ANNOTATED
    project_id: str
    dataset_id: str
    dataset_version: str
    base_lance_version: str
    created_at: datetime
    content_hash: str = Field(pattern=SHA256_PATTERN)
    annotations_uri: str
    annotations_content_sha256: str = Field(pattern=SHA256_PATTERN)
    training_manifest_uri: str
    training_manifest_content_sha256: str = Field(pattern=SHA256_PATTERN)
    rollouts: tuple[PublishedRolloutV1, ...]
    excluded_rollouts: tuple[ExcludedRolloutV1, ...] = ()

    @property
    def annotations_asset(self) -> PublicationAssetV1:
        return PublicationAssetV1(
            uri=self.annotations_uri,
            media_type="application/vnd.hc.annotations-lance+json",
            content_sha256=self.annotations_content_sha256,
            size_bytes=0,
        )


class DatasetVersionPublishedV1(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_type: str = "DatasetVersionPublishedV1"
    schema_version: int = 1
    project_id: str
    dataset_id: str
    dataset_version: str
    manifest_content_hash: str = Field(pattern=SHA256_PATTERN)


class ExportStepV1(BaseModel):
    """One synchronized logical Step supplied to an exporter."""

    model_config = ConfigDict(frozen=True)

    rollout_id: str
    step_index: int = Field(ge=0)
    timestamp_ns: int = Field(ge=0)
    modalities: dict[str, Any]
    source_timestamps_ns: dict[str, tuple[int, ...]] = Field(default_factory=dict)
    time_error_ns: dict[str, int | None] = Field(default_factory=dict)
    valid: dict[str, bool] = Field(default_factory=dict)
    repeated: dict[str, bool] = Field(default_factory=dict)
    sample_valid: bool = True


class ExportEligibilityV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    project_id: str
    dataset_id: str
    dataset_version: str
    data_stage: ExportDataStage = ExportDataStage.ANNOTATED
    eligible_episode_ids: tuple[str, ...]


class ExportDatasetRequestV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    project_id: str = Field(min_length=1)
    format: ExportFormatKey
    implementation_version: str | None = Field(default=None, pattern=VERSION_PATTERN)
    data_stage: ExportDataStage = ExportDataStage.ANNOTATED
    episode_ids: tuple[str, ...] | None = Field(default=None, min_length=1, max_length=10000)


class ExportResultV1(BaseModel):
    model_config = ConfigDict(frozen=True)

    format: ExportFormatKey
    project_id: str
    dataset_id: str
    dataset_version: str
    manifest_content_hash: str = Field(pattern=SHA256_PATTERN)
    attempt_id: str = Field(min_length=1)
    artifact_uri: str
    download_uri: str
    artifact_content_hash: str = Field(pattern=SHA256_PATTERN)
    row_count: int = Field(ge=0)
    media_type: str


class ExportJobResultV1(BaseModel):
    """A completed export fact that deliberately omits physical locators and grants."""

    model_config = ConfigDict(frozen=True)

    format: ExportFormatKey
    project_id: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)
    dataset_version: str = Field(min_length=1)
    manifest_content_hash: str = Field(pattern=SHA256_PATTERN)
    attempt_id: str = Field(min_length=1)
    artifact_content_hash: str = Field(pattern=SHA256_PATTERN)
    row_count: int = Field(ge=0)
    media_type: str = Field(min_length=1)


class ExportJobProgressV1(BaseModel):
    """Progress over the three durable export phases, never an estimated byte rate."""

    model_config = ConfigDict(frozen=True)

    phase: str = Field(min_length=1)
    completed_phases: int = Field(ge=0)
    total_phases: int = Field(gt=0)

    @model_validator(mode="after")
    def validate_bounds(self) -> ExportJobProgressV1:
        if self.completed_phases > self.total_phases:
            raise ValueError("completed_phases cannot exceed total_phases")
        return self


class ExportJobV1(BaseModel):
    """One durable export workflow, projected without a reusable download grant."""

    model_config = ConfigDict(frozen=True)

    job_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)
    dataset_version: str = Field(min_length=1)
    format: ExportFormatKey
    attempt_id: str = Field(min_length=1)
    status: ExportJobStatus
    stage: str = Field(min_length=1)
    progress: ExportJobProgressV1
    cancellation_requested: bool
    result: ExportJobResultV1 | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime


class ExportDownloadAuthorizationV1(BaseModel):
    """A fresh, bearer-authorized short-lived object-store GET capability."""

    model_config = ConfigDict(frozen=True)

    job_id: str = Field(min_length=1)
    format: ExportFormatKey
    download_url: str = Field(min_length=1)
    expires_at: datetime
    artifact_content_hash: str = Field(pattern=SHA256_PATTERN)
    media_type: str = Field(min_length=1)
