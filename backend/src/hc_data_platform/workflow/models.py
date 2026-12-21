"""Immutable typed contracts for Temporal workflows and activities."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal
from urllib.parse import quote, unquote
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

from hc_data_platform.aligned_media.models import (
    AlignedMediaArtifactV1,
    AlignmentStagingArtifactV1,
)
from hc_data_platform.alignment.models import (
    AlignedFragmentManifestV1 as StagedFragmentManifestV1,
)
from hc_data_platform.dataset_registry.models import DatasetIngestViewerTarget
from hc_data_platform.episode_store.bundle_plan import EpisodeBundlePlan
from hc_data_platform.episode_store.catalog_models import (
    CollectionVersion,
    EpisodeDerivedReady,
    validate_commit_pair,
)
from hc_data_platform.episode_store.mcap_plan import McapEpisodePlan
from hc_data_platform.episode_store.native_plan import NativeEpisodePlan
from hc_data_platform.ingest.models import ManifestPreflightResultV1
from hc_data_platform.data_formats.catalog_models import (
    AlignedFragmentManifestV1 as CatalogFragmentManifestV1,
)
from hc_data_platform.data_formats.catalog_models import DatasetVersionRef, DerivedReadyV1, StepRecord
from hc_data_platform.quality.models import QcReportV1, QualityInputV1, QualityProfileV1
from hc_data_platform.verification.models import RawVerificationReportV1

from .internal.base_models import (
    AlignmentActivityInput as AlignmentActivityInput,
)
from .internal.base_models import (
    FrameSelectionManifestRefV1 as FrameSelectionManifestRefV1,
)
from .internal.base_models import (
    IngestProjectionSourceV1 as IngestProjectionSourceV1,
)
from .internal.base_models import (
    ProjectionMaterializationV1 as ProjectionMaterializationV1,
)
from .internal.continuous_models import (
    AutomaticAnnotationActivityInput as AutomaticAnnotationActivityInput,
)
from .internal.continuous_models import (
    AutomaticAnnotationActivityOutput as AutomaticAnnotationActivityOutput,
)
from .internal.continuous_models import (
    ContinuousEpisodeAlignmentActivityOutput as ContinuousEpisodeAlignmentActivityOutput,
)
from .internal.continuous_models import (
    ContinuousEpisodeAssetV1 as ContinuousEpisodeAssetV1,
)
from .internal.continuous_models import (
    ContinuousEpisodeBundleCommitActivityInput as ContinuousEpisodeBundleCommitActivityInput,
)
from .internal.continuous_models import (
    ContinuousEpisodeProjectionSourceV1 as ContinuousEpisodeProjectionSourceV1,
)
from .internal.continuous_models import (
    ContinuousEpisodeQcActivityOutput as ContinuousEpisodeQcActivityOutput,
)
from .internal.continuous_models import (
    ContinuousEpisodeStateActivityInput as ContinuousEpisodeStateActivityInput,
)
from .internal.continuous_models import (
    ContinuousEpisodeStateActivityOutput as ContinuousEpisodeStateActivityOutput,
)
from .internal.continuous_models import (
    ContinuousEpisodeWorkflowInput as ContinuousEpisodeWorkflowInput,
)
from .internal.publication_models import (
    AlignedMediaActivityInput as AlignedMediaActivityInput,
)
from .internal.publication_models import (
    AlignedMediaActivityOutput as AlignedMediaActivityOutput,
)
from .internal.publication_models import (
    AlignedMediaCleanupActivityInput as AlignedMediaCleanupActivityInput,
)
from .internal.publication_models import (
    AlignedMediaCleanupActivityOutput as AlignedMediaCleanupActivityOutput,
)
from .internal.publication_models import (
    AlignmentStagingCleanupActivityInput as AlignmentStagingCleanupActivityInput,
)
from .internal.publication_models import (
    AlignmentStagingCleanupActivityOutput as AlignmentStagingCleanupActivityOutput,
)
from .internal.publication_models import (
    AnnotationReviewPreparationWorkflowInput as AnnotationReviewPreparationWorkflowInput,
)
from .internal.publication_models import (
    CatalogReconciliationActivityInput as CatalogReconciliationActivityInput,
)
from .internal.publication_models import (
    CatalogReconciliationActivityOutput as CatalogReconciliationActivityOutput,
)
from .internal.publication_models import (
    CatalogReconciliationWorkflowInput as CatalogReconciliationWorkflowInput,
)
from .internal.publication_models import (
    ExportActivityInput as ExportActivityInput,
)
from .internal.publication_models import (
    ExportActivityOutput as ExportActivityOutput,
)
from .internal.publication_models import (
    ExportArtifactVerificationActivityInput as ExportArtifactVerificationActivityInput,
)
from .internal.publication_models import (
    ExportArtifactVerificationActivityOutput as ExportArtifactVerificationActivityOutput,
)
from .internal.publication_models import (
    ExportImplementationInput as ExportImplementationInput,
)
from .internal.publication_models import (
    ExportPreflightActivityInput as ExportPreflightActivityInput,
)
from .internal.publication_models import (
    ExportPreflightActivityOutput as ExportPreflightActivityOutput,
)
from .internal.publication_models import (
    ExportWorkflowInput as ExportWorkflowInput,
)
from .internal.publication_models import (
    PreparedAlignedMediaV1 as PreparedAlignedMediaV1,
)
from .internal.publication_models import (
    PreparedBundleCommitActivityInput as PreparedBundleCommitActivityInput,
)
from .internal.publication_models import (
    PublishActivityInput as PublishActivityInput,
)
from .internal.publication_models import (
    PublishActivityOutput as PublishActivityOutput,
)
from .internal.publication_models import (
    PublishDatasetWorkflowInput as PublishDatasetWorkflowInput,
)
from .internal.publication_models import (
    PublishReconciliationActivityInput as PublishReconciliationActivityInput,
)
from .internal.publication_models import (
    PublishReconciliationActivityOutput as PublishReconciliationActivityOutput,
)
from .internal.publication_models import (
    PublishReconciliationWorkflowInput as PublishReconciliationWorkflowInput,
)


class JobStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    TECHNICAL_FAILED = "TECHNICAL_FAILED"
    QUALITY_RISK = "QUALITY_RISK"
    QUALITY_REJECTED = "QUALITY_REJECTED"
    CANCELLED = "CANCELLED"



TERMINAL_JOB_STATUSES = frozenset(
    {
        JobStatus.SUCCEEDED,
        JobStatus.TECHNICAL_FAILED,
        JobStatus.QUALITY_RISK,
        JobStatus.QUALITY_REJECTED,
        JobStatus.CANCELLED,
    }
)



class QualityOutcome(str, Enum):
    """Compatibility outcome used by the dependency-free reference workflow."""

    PASS = "PASS"
    RISK = "RISK"
    REJECT = "REJECT"



class WorkflowKind(str, Enum):
    INGEST_ROLLOUT = "ingest-rollout"
    CONTINUOUS_EPISODE = "continuous-episode"
    DATASET_WRITER = "dataset-writer"
    PUBLISH_DATASET = "publish-dataset"
    EXPORT = "export"
    CATALOG_RECONCILIATION = "catalog-reconciliation"
    PUBLISH_RECONCILIATION = "publish-reconciliation"
    ANNOTATION_REVIEW_PREPARATION = "annotation-review-preparation"



class JobRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    job_id: str = Field(default_factory=lambda: str(uuid4()))
    workflow_id: str
    workflow_run_id: str | None = None
    workflow_version: str = "v1"
    job_type: str
    project_id: str
    resource_id: str
    status: JobStatus = JobStatus.PENDING
    stage: str = "pending"
    attempt: int = 0
    result: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None
    cancellation_requested: bool = False
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))



class JobListV1(BaseModel):
    items: tuple[JobRecord, ...]
    total: int = Field(ge=0)



class WorkflowJobPersistenceActivityInput(BaseModel):
    """Verified tenant scope plus the latest durable workflow job snapshot."""

    model_config = ConfigDict(frozen=True)

    organization_id: str = Field(min_length=1)
    region_code: str = Field(min_length=1)
    job: JobRecord



def _workflow_part(value: str | Enum) -> str:
    raw = value.value if isinstance(value, Enum) else value
    if not isinstance(raw, str) or not raw:
        raise ValueError("workflow identity parts must be non-empty strings")
    return quote(raw, safe="-._~")



def workflow_id(
    kind: str | WorkflowKind,
    project_id: str,
    resource_id: str,
    version: str = "v1",
) -> str:
    """Build the stable ``kind+version+project+resource`` Temporal identity."""

    return ":".join(
        (
            _workflow_part(kind),
            _workflow_part(version),
            _workflow_part(project_id),
            _workflow_part(resource_id),
        )
    )



def continuous_episode_workflow_id(
    organization_id: str, project_id: str, region_code: str, recording_id: str, episode_id: str
) -> str:
    """New tasks bind the full tenant scope; old persisted workflow IDs stay valid."""
    import hashlib
    import json

    parts = (organization_id, project_id, region_code, recording_id, episode_id)
    for part in parts:
        _workflow_part(part)
    resource = hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()
    return workflow_id(WorkflowKind.CONTINUOUS_EPISODE, project_id, resource, version="v2")



def ingest_rollout_workflow_id(
    organization_id: str, project_id: str, region_code: str, rollout_id: str
) -> str:
    """MCAP dispatch identity includes the tenant, like continuous Episodes."""
    import hashlib
    import json

    parts = (organization_id, project_id, region_code, rollout_id)
    for part in parts:
        _workflow_part(part)
    resource = hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()
    return workflow_id(WorkflowKind.INGEST_ROLLOUT, project_id, resource, version="v2")



def parse_workflow_id(value: str) -> tuple[str, str, str, str]:
    parts = value.split(":")
    if len(parts) != 4 or any(not part for part in parts):
        raise ValueError("workflow ID must contain kind, version, project, and resource")
    return tuple(unquote(part) for part in parts)  # type: ignore[return-value]



class VerificationActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    organization_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    region_code: str = Field(min_length=1)
    rollout_id: str = Field(min_length=1)
    object_key: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    required_topics: frozenset[str]
    known_optional_topics: frozenset[str] = frozenset()



class VerificationActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    report: RawVerificationReportV1



class ManifestActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    project_id: str = Field(min_length=1)
    region_code: str = Field(min_length=1)
    rollout_id: str = Field(min_length=1)
    data_package_id: str = Field(min_length=1)
    manifest_key: str = Field(min_length=1, max_length=2048)
    manifest_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")



class ManifestActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    preflight: ManifestPreflightResultV1



class ProjectionMaterializationActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: IngestProjectionSourceV1



class ProjectionMaterializationActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: IngestProjectionSourceV1



class ProjectionCleanupActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: IngestProjectionSourceV1



class ProjectionCleanupActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    deleted: bool = True



class QualityActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    # Absent historical tasks retain their original projection semantics.
    numeric_projection_revision: Literal["mcap-numeric-quality/1"] | None = None

    organization_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    region_code: str = Field(min_length=1)
    data: QualityInputV1 | None = None
    source: IngestProjectionSourceV1 | None = None
    profile: QualityProfileV1
    decision_source: Literal["AUTOMATIC"] = "AUTOMATIC"

    @model_validator(mode="after")
    def exactly_one_data_source(self) -> QualityActivityInput:
        if (self.data is None) == (self.source is None):
            raise ValueError("quality input requires exactly one of data or source")
        if self.source is not None and (
            self.organization_id != self.source.organization_id
            or self.project_id != self.source.project_id
            or self.region_code != self.source.region_code
        ):
            raise ValueError("quality source scope must match the activity scope")
        return self



class QualityActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    report: QcReportV1



class CatalogFragmentPayloadV1(BaseModel):
    """Adapter output handed unchanged to the Lance catalog port."""

    model_config = ConfigDict(frozen=True)

    manifest: CatalogFragmentManifestV1
    steps: tuple[StepRecord, ...]



class AlignmentActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    staged_manifest: StagedFragmentManifestV1
    catalog_fragment: CatalogFragmentPayloadV1 | None = None
    dataset_version: DatasetVersionRef | CollectionVersion | None = None
    derived_ready: DerivedReadyV1 | EpisodeDerivedReady | None = None
    viewer_target: DatasetIngestViewerTarget | None = None
    alignment_staging: AlignmentStagingArtifactV1 | None = None
    expected_dataset_version: int | None = Field(default=None, ge=1)
    native_package_plan: NativeEpisodePlan | McapEpisodePlan | None = None

    @model_validator(mode="after")
    def complete_inline_commit(self) -> AlignmentActivityOutput:
        if (self.dataset_version is None) != (self.derived_ready is None):
            raise ValueError("inline alignment commit must return both version results")
        if self.dataset_version is not None:
            validate_commit_pair(self.dataset_version, self.derived_ready)
        if (
            self.dataset_version is not None
            and self.catalog_fragment is not None
            and self.catalog_fragment.steps
        ):
            raise ValueError("inline alignment commit must not return Step payloads")
        if self.viewer_target is not None:
            if self.dataset_version is None or self.derived_ready is None:
                raise ValueError("viewer target requires a complete inline data commit")
            version_id = (
                self.dataset_version.version_id
                if isinstance(self.dataset_version, CollectionVersion)
                else f"version_lance_{self.dataset_version.version}"
            )
            if (
                self.viewer_target.dataset_id != self.dataset_version.dataset_id
                or self.viewer_target.version_id != version_id
            ):
                raise ValueError("viewer target must match the immutable Dataset version")
        return self



class IngestSourceProcessingActivityInput(BaseModel):
    """One worker-local Raw download used for verification, QC, and alignment."""

    model_config = ConfigDict(frozen=True)

    verification: VerificationActivityInput
    quality: QualityActivityInput
    alignment: AlignmentActivityInput

    @model_validator(mode="after")
    def matching_source_lineage(self) -> IngestSourceProcessingActivityInput:
        quality_source = self.quality.source
        alignment_source = self.alignment.source
        if quality_source is None or alignment_source is None or quality_source != alignment_source:
            raise ValueError("combined ingest processing requires one shared raw source")
        if (
            self.verification.project_id != quality_source.project_id
            or self.verification.region_code != quality_source.region_code
            or self.verification.rollout_id != quality_source.rollout_id
            or self.verification.object_key != quality_source.object_key
            or self.verification.source_sha256 != quality_source.source_sha256
        ):
            raise ValueError("verification lineage must match the shared raw source")
        return self



class IngestSourceProcessingActivityOutput(BaseModel):
    """Bounded results only; raw samples and temporary files never enter history."""

    model_config = ConfigDict(frozen=True)

    verification: VerificationActivityOutput
    quality: QualityActivityOutput | None = None
    alignment: AlignmentActivityOutput | None = None
    frame_selection: FrameSelectionManifestRefV1 | None = None



class AlignedBundleCommitActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    alignment: AlignmentActivityInput
    staged_manifest: StagedFragmentManifestV1
    alignment_staging: AlignmentStagingArtifactV1
    # Absent for package commits: collection version is assigned transactionally
    # after this independent Episode package, never borrowed from a Lance head.
    expected_dataset_version: int | None = Field(default=None, ge=1)
    package_plan: EpisodeBundlePlan | NativeEpisodePlan | McapEpisodePlan | None = None
    expected_camera_ids: tuple[str, ...]
    media_artifacts: tuple[AlignedMediaArtifactV1, ...]

    @model_validator(mode="after")
    def storage_commit_contract(self):
        if self.package_plan is None:
            if self.expected_dataset_version is None:
                raise ValueError("historical bundle commit requires its reserved Dataset version")
        else:
            if self.expected_dataset_version is not None:
                raise ValueError("Episode package commit cannot reserve a Lance Dataset version")
            self.package_plan.validate_bundle(
                self.alignment, self.staged_manifest, self.alignment_staging, self.media_artifacts
            )
        return self



class AlignedBundleCommitActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    version: DatasetVersionRef | CollectionVersion
    derived_ready: DerivedReadyV1 | EpisodeDerivedReady
    viewer_target: DatasetIngestViewerTarget

    @model_validator(mode="after")
    def consistent_commit(self):
        validate_commit_pair(self.version, self.derived_ready)
        if isinstance(self.version, CollectionVersion) and (
            self.viewer_target.version_id != self.version.version_id
            or self.viewer_target.dataset_id != self.version.dataset_id
            or self.viewer_target.episode_id != self.derived_ready.data.identity.episode_id
        ):
            raise ValueError("viewer target differs from the committed Episode package")
        return self



class CatalogCommitActivityInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    fragment: CatalogFragmentPayloadV1



def compact_dataset_version_summary(
    version: DatasetVersionRef | CollectionVersion,
) -> dict[str, Any]:
    """Serialize a version reference for workflow job results without copying all episode refs."""
    payload = version.model_dump(mode="json")
    episodes = payload.pop("episodes", None)
    if isinstance(episodes, list):
        payload["episode_count"] = len(episodes)
    return payload


class CatalogCommitActivityOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    version: DatasetVersionRef | CollectionVersion
    derived_ready: DerivedReadyV1 | EpisodeDerivedReady

    @model_validator(mode="after")
    def consistent_commit(self):
        validate_commit_pair(self.version, self.derived_ready)
        return self



class IngestRolloutWorkflowInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    organization_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    region_code: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)
    rollout_id: str = Field(min_length=1)
    automatic_qc_run_id: str = Field(default="initial", min_length=1, max_length=128)
    processing_attempt: int = Field(default=1, ge=1, le=3)
    # False preserves old persisted inputs; new format adapters explicitly opt in.
    parallel_preparation: bool = False
    media_task_queue: str = Field(min_length=1, max_length=255)
    manifest: ManifestActivityInput
    verification: VerificationActivityInput
    quality: QualityActivityInput
    alignment: AlignmentActivityInput

    @model_validator(mode="after")
    def consistent_lineage(self) -> IngestRolloutWorkflowInput:
        quality_lineage = self.quality.data or self.quality.source
        alignment_lineage = self.alignment.data or self.alignment.source
        if quality_lineage is None or alignment_lineage is None:
            raise ValueError("ingest activity lineage is missing")
        rollout_ids = {
            self.rollout_id,
            self.manifest.rollout_id,
            self.verification.rollout_id,
            quality_lineage.rollout_id,
            alignment_lineage.rollout_id,
        }
        source_hashes = {
            self.verification.source_sha256,
            quality_lineage.source_sha256,
            alignment_lineage.source_sha256,
        }
        if len(rollout_ids) != 1:
            raise ValueError("all ingest activity inputs must reference the same rollout")
        if len(source_hashes) != 1:
            raise ValueError("all ingest activity inputs must reference the same Raw hash")
        if self.manifest.source_sha256 not in source_hashes:
            raise ValueError("Manifest and ingest activity inputs must reference the same Raw hash")
        project_ids = {
            self.manifest.project_id,
            self.verification.project_id,
            self.quality.project_id,
            self.alignment.project_id,
        }
        if project_ids != {self.project_id}:
            raise ValueError("all ingest activity project_ids must match workflow project_id")
        region_codes = {
            self.manifest.region_code,
            self.verification.region_code,
            self.quality.region_code,
            self.alignment.region_code,
        }
        if region_codes != {self.region_code}:
            raise ValueError("all ingest activity region_codes must match workflow region_code")
        if self.alignment.dataset_id != self.dataset_id:
            raise ValueError("alignment dataset_id must match workflow dataset_id")
        source_organizations = {
            source.organization_id
            for source in (self.quality.source, self.alignment.source)
            if source is not None
        }
        if len(source_organizations) > 1:
            raise ValueError("all ingest projection sources must match one organization_id")
        if source_organizations and source_organizations != {self.organization_id}:
            raise ValueError("ingest organization_id must match every projection source")
        if self.verification.organization_id != self.organization_id:
            raise ValueError("verification organization_id must match workflow organization_id")
        if self.alignment.organization_id != self.organization_id:
            raise ValueError("alignment organization_id must match workflow organization_id")
        return self



class DatasetWriterWorkflowInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    project_id: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)
    resource_id: str = Field(min_length=1)
    commit: CatalogCommitActivityInput | AlignedBundleCommitActivityInput

    @model_validator(mode="before")
    @classmethod
    def unambiguous_commit_shape(cls, value):
        commit = value.get("commit") if isinstance(value, dict) else None
        if (
            isinstance(commit, dict)
            and "fragment" in commit
            and ("alignment" in commit or "package_plan" in commit)
        ):
            raise ValueError("writer input cannot mix historical and Episode package commits")
        return value

    @model_validator(mode="after")
    def package_target(self):
        if isinstance(self.commit, AlignedBundleCommitActivityInput):
            plan = self.commit.package_plan
            if plan is None or (
                plan.input.identity.project_id != self.project_id
                or plan.input.identity.dataset_id != self.dataset_id
                or plan.input.identity.rollout_id != self.resource_id
            ):
                raise ValueError("package writer workflow differs from its frozen commit target")
        return self

