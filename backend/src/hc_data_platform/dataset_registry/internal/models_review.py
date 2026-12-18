"""Dataset-version bootstrap, episode revision, schema, review, and deletion models for P05."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, model_validator

from hc_data_platform.episode_store.models import DataVersionRef

from .models_base import (
    DatasetId,
    DatasetPageBlockedReason,
    DatasetPageContentReference,
    DatasetPageContentSnapshot,
    DatasetPageInfo,
    DatasetPageManifestSummary,
    DatasetPageMeta,
    DatasetPageRevisionSnapshotReference,
    DatasetPageScope,
    DatasetPageVersion,
    DatasetVersionId,
    DecimalString,
    DraftId,
    EpisodeId,
    EpisodeRevisionId,
    ReviewDecisionId,
    ReviewFindingId,
    _DatasetPageModel,
)

# P07 owns fixed-version delivery, review, and inspection facts.  These are
# deliberately separate from the P06 overview projections: every detail read
# is pinned to an immutable content snapshot or an explicit operational
# revision, and no storage locator, credential, or raw object path can be
# represented by these wire models.
EpisodeStreamId = Annotated[
    str,
    Field(pattern=r"^stream_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$"),
]


class DatasetPageVersionBootstrapData(_DatasetPageModel):
    scope: DatasetPageScope
    dataset_id: DatasetId
    version_id: DatasetVersionId
    snapshot_token: str = Field(min_length=16, max_length=2048)
    operational_revision: str = Field(min_length=1, max_length=256)
    version: DatasetPageVersion


class DatasetPageVersionBootstrapEnvelope(_DatasetPageModel):
    data: DatasetPageVersionBootstrapData
    meta: DatasetPageMeta


class DatasetPageEpisodeStream(_DatasetPageModel):
    episode_stream_id: EpisodeStreamId
    channel_path: str = Field(min_length=1, max_length=512)
    kind: str = Field(min_length=1, max_length=64)
    t_start_ns: DecimalString
    t_end_ns: DecimalString
    aligned_media_binding: DatasetPageEpisodeAlignedMediaBinding | None = None
    data_binding: DatasetPageEpisodeDataBinding | None = None
    package_binding: DatasetPageEpisodePackageBinding | None = None

    @model_validator(mode="after")
    def validate_aligned_media_binding_kind(self) -> DatasetPageEpisodeStream:
        if self.package_binding is not None and (
            self.aligned_media_binding is not None or self.data_binding is not None
        ):
            raise ValueError("a stream must bind to exactly one storage representation")
        if self.aligned_media_binding is not None and self.kind.strip().upper() not in {
            "VIDEO",
            "RGB",
            "RGB_VIDEO",
            "DEPTH",
        }:
            raise ValueError("aligned_media_binding is only valid for RGB or depth camera streams")
        non_camera_kinds = {
            "POINTCLOUD",
            "JOINT_STATE",
            "ACTION",
            "FORCE",
            "POSE",
            "IMU",
            "TACTILE",
            "EVENT",
        }
        kind = self.kind.strip().upper()
        if self.package_binding is not None:
            camera = kind in {"VIDEO", "RGB", "RGB_VIDEO", "DEPTH"}
            if camera != (self.package_binding.value_kind is None):
                raise ValueError("package camera/numeric binding kind mismatch")
            if not camera:
                expected = (
                    {"POINTCLOUD_XYZ"}
                    if kind == "POINTCLOUD"
                    else {"EVENT"}
                    if kind == "EVENT"
                    else {"SCALAR", "VECTOR"}
                )
                if kind not in non_camera_kinds or self.package_binding.value_kind not in expected:
                    raise ValueError("package stream value kind differs from its modality")
        if self.data_binding is not None and kind not in non_camera_kinds:
            raise ValueError("data_binding is only valid for supported non-camera streams")
        if self.data_binding is not None and kind == "POINTCLOUD":
            if self.data_binding.value_kind != "POINTCLOUD_XYZ":
                raise ValueError("pointcloud data_binding must use POINTCLOUD_XYZ")
        elif self.data_binding is not None and kind == "EVENT":
            if self.data_binding.value_kind != "EVENT":
                raise ValueError("event data_binding must use EVENT")
        elif self.data_binding is not None and self.data_binding.value_kind not in {
            "SCALAR",
            "VECTOR",
        }:
            raise ValueError("numeric stream data_binding must use SCALAR or VECTOR")
        return self


class DatasetPageEpisodeAlignedMediaBinding(_DatasetPageModel):
    """Immutable logical selector for one already-READY canonical MP4."""

    rollout_id: str = Field(min_length=1, max_length=256)
    dataset_version: int = Field(ge=1)
    artifact_id: str = Field(min_length=1, max_length=256)
    camera_id: str = Field(min_length=1, max_length=256)
    fps: Literal[30] = 30
    start_step: int = Field(ge=0, le=9_007_199_254_740_991)
    end_step: int = Field(gt=0, le=9_007_199_254_740_991)

    @model_validator(mode="after")
    def validate_window(self) -> DatasetPageEpisodeAlignedMediaBinding:
        if self.end_step <= self.start_step:
            raise ValueError("end_step must be greater than start_step")
        return self


class DatasetPageEpisodeDataBinding(_DatasetPageModel):
    """Immutable logical lineage for a non-camera Viewer stream.

    This is intentionally narrower than a Lance row: it carries the committed
    catalog version, rollout, modality name and declared value shape, never a
    physical table/object location or arbitrary expression.  The browser can
    therefore request only the bounded step interval promised by its immutable
    episode revision.
    """

    rollout_id: str = Field(min_length=1, max_length=256)
    lance_version: int = Field(ge=1)
    modality_key: str = Field(min_length=1, max_length=512)
    value_kind: Literal["SCALAR", "VECTOR", "POINTCLOUD_XYZ", "EVENT"]
    start_step: int = Field(ge=0, le=9_007_199_254_740_991)
    end_step: int = Field(gt=0, le=9_007_199_254_740_991)

    @model_validator(mode="after")
    def validate_window(self) -> DatasetPageEpisodeDataBinding:
        if self.end_step <= self.start_step:
            raise ValueError("end_step must be greater than start_step")
        return self


class DatasetPageEpisodePackageBinding(_DatasetPageModel):
    """Exact committed package binding for either a numeric or RGB/depth stream."""

    data: DataVersionRef
    rollout_id: str = Field(min_length=1, max_length=256)
    feature_key: str = Field(min_length=1, max_length=512)
    modality_key: str = Field(min_length=1, max_length=512)
    value_kind: Literal["SCALAR", "VECTOR", "POINTCLOUD_XYZ", "EVENT"] | None = None
    start_step: int = Field(ge=0)
    end_step: int = Field(gt=0)

    @model_validator(mode="after")
    def validate_reference(self) -> DatasetPageEpisodePackageBinding:
        if (
            self.rollout_id != self.data.identity.rollout_id
            or not self.start_step < self.end_step <= self.data.frame_count
        ):
            raise ValueError("package stream identity/window differs from committed data")
        return self


class DatasetPageEpisodeRevision(_DatasetPageModel):
    scope: DatasetPageScope
    dataset_id: DatasetId
    version_id: DatasetVersionId
    episode_id: EpisodeId
    revision_id: EpisodeRevisionId
    ordinal: int = Field(ge=0)
    content_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    started_at_ns: DecimalString
    duration_ns: DecimalString
    streams: tuple[DatasetPageEpisodeStream, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_package_scope(self) -> DatasetPageEpisodeRevision:
        for stream in self.streams:
            if binding := stream.package_binding:
                identity = binding.data.identity
                if (
                    identity.scope
                    != (self.scope.organization_id, self.scope.project_id, self.scope.region_code)
                    or identity.dataset_id != self.dataset_id
                    or identity.episode_id != self.episode_id
                ):
                    raise ValueError("package stream is outside the immutable Episode revision")
        return self


class DatasetPageEpisodeRevisionEnvelope(_DatasetPageModel):
    data: DatasetPageEpisodeRevision
    meta: DatasetPageMeta


class DatasetPageEpisodeRevisionHistoryItem(_DatasetPageModel):
    """One immutable Episode selection as it appeared in a Dataset version.

    A revision is never overwritten. Restoring a historical selection must
    therefore create a later candidate version; this read model lets a caller
    inspect the exact historical version before initiating that workflow.
    """

    scope: DatasetPageScope
    dataset_id: DatasetId
    episode_id: EpisodeId
    version_id: DatasetVersionId
    display_version: str = Field(min_length=1, max_length=64)
    version_kind: Literal["RAW", "CLEANED"]
    version_status: Literal["REVIEWING", "RETURNED", "READY"]
    version_created_at: datetime
    version_published_at: datetime | None = None
    selected_revision: DatasetPageRevisionSnapshotReference

    @model_validator(mode="after")
    def validate_selected_revision(self) -> DatasetPageEpisodeRevisionHistoryItem:
        if self.selected_revision.episode_id != self.episode_id:
            raise ValueError("selected revision must belong to the history Episode")
        return self


class DatasetPageEpisodeRevisionHistoryEnvelope(_DatasetPageModel):
    items: tuple[DatasetPageEpisodeRevisionHistoryItem, ...]
    page_info: DatasetPageInfo
    snapshot_at: datetime
    snapshot_id: str = Field(min_length=1, max_length=256)
    scope: DatasetPageScope
    request_id: str = Field(min_length=1, max_length=128)
    contract_version: Literal["dataset-version-review.v1alpha1"] = "dataset-version-review.v1alpha1"


class DatasetIngestViewerTarget(_DatasetPageModel):
    """Compact stable route identity returned after an ingest projection commits."""

    schema_version: Literal["dataset-ingest-viewer-target/v1"] = "dataset-ingest-viewer-target/v1"
    dataset_id: DatasetId
    version_id: DatasetVersionId
    episode_id: EpisodeId
    revision_id: EpisodeRevisionId


class DatasetPageVersionSchemaChannel(_DatasetPageModel):
    channel_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=256)
    data_type: str = Field(min_length=1, max_length=128)
    unit: str | None = Field(default=None, max_length=128)


class DatasetPageVersionSchemaDetail(_DatasetPageModel):
    """Stored schema facts before the service binds a signed snapshot token."""

    scope: DatasetPageScope
    dataset_id: DatasetId
    version_id: DatasetVersionId
    schema_snapshot: DatasetPageContentReference
    channel_count: DecimalString
    channels: tuple[DatasetPageVersionSchemaChannel, ...] = ()


class DatasetPageVersionSchema(_DatasetPageModel):
    scope: DatasetPageScope
    dataset_id: DatasetId
    version_id: DatasetVersionId
    snapshot_token: str = Field(min_length=16, max_length=2048)
    schema_snapshot: DatasetPageContentReference
    channel_count: DecimalString
    channels: tuple[DatasetPageVersionSchemaChannel, ...] = ()


class DatasetPageVersionSchemaEnvelope(_DatasetPageModel):
    data: DatasetPageVersionSchema
    meta: DatasetPageMeta


class DatasetPageVersionContentProjection(_DatasetPageModel):
    """Immutable content facts used to derive a P07 snapshot token."""

    scope: DatasetPageScope
    dataset_id: DatasetId
    version_id: DatasetVersionId
    content_snapshot: DatasetPageContentSnapshot
    manifest: DatasetPageManifestSummary
    operational_revision: str = Field(min_length=1, max_length=256)


class DatasetPageManifestEntry(_DatasetPageModel):
    entry_id: str = Field(min_length=1, max_length=256)
    episode_id: EpisodeId
    revision_id: EpisodeRevisionId
    role: Literal["SOURCE", "REVISION", "INDEX", "METADATA"]
    size_bytes: DecimalString
    sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    safe_locator: str | None = Field(default=None, max_length=256)


class DatasetPageVersionManifestEntryRecord(_DatasetPageModel):
    """Scoped persistence wrapper; the browser manifest row intentionally has no scope."""

    scope: DatasetPageScope
    dataset_id: DatasetId
    version_id: DatasetVersionId
    entry: DatasetPageManifestEntry


class DatasetPageVersionManifestEnvelope(_DatasetPageModel):
    items: tuple[DatasetPageManifestEntry, ...]
    page_info: DatasetPageInfo
    snapshot_at: datetime
    snapshot_id: str = Field(min_length=1, max_length=256)
    scope: DatasetPageScope
    request_id: str = Field(min_length=1, max_length=128)
    contract_version: Literal["dataset-version-review.v1alpha1"] = "dataset-version-review.v1alpha1"
    dataset_id: DatasetId
    version_id: DatasetVersionId
    content_snapshot_id: str = Field(min_length=1, max_length=256)
    manifest: DatasetPageManifestSummary


class DatasetPageRequiredStorageItem(_DatasetPageModel):
    scope: DatasetPageScope
    dataset_id: DatasetId
    version_id: DatasetVersionId
    object_id: str = Field(min_length=1, max_length=128)
    role: Literal["SOURCE", "REVISION", "INDEX", "METADATA", "PREVIEW", "EXPORT"]
    size_bytes: DecimalString
    reuse: Literal["NEW", "REUSED", "SHARED", "UNKNOWN"]
    protection: Literal["NONE", "RETENTION", "LEGAL_HOLD", "IMMUTABLE", "UNKNOWN"]
    safe_locator: str | None = Field(default=None, max_length=256)


class DatasetPageRequiredStorageEnvelope(_DatasetPageModel):
    items: tuple[DatasetPageRequiredStorageItem, ...]
    page_info: DatasetPageInfo
    snapshot_at: datetime
    snapshot_id: str = Field(min_length=1, max_length=256)
    scope: DatasetPageScope
    request_id: str = Field(min_length=1, max_length=128)
    contract_version: Literal["dataset-version-review.v1alpha1"] = "dataset-version-review.v1alpha1"


class DatasetPageOperationalInventoryItem(_DatasetPageModel):
    scope: DatasetPageScope
    dataset_id: DatasetId
    version_id: DatasetVersionId
    inventory_id: str = Field(min_length=1, max_length=128)
    kind: Literal["PREVIEW", "EXPORT", "MATERIALIZATION"]
    operational_revision: str = Field(min_length=1, max_length=256)
    status: Literal["QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "EXPIRED", "STALE"]
    size_bytes: DecimalString
    job_id: str | None = Field(default=None, min_length=1, max_length=128)
    created_at: datetime
    completed_at: datetime | None = None


class DatasetPageOperationalInventoryEnvelope(_DatasetPageModel):
    items: tuple[DatasetPageOperationalInventoryItem, ...]
    page_info: DatasetPageInfo
    snapshot_at: datetime
    snapshot_id: str = Field(min_length=1, max_length=256)
    scope: DatasetPageScope
    request_id: str = Field(min_length=1, max_length=128)
    contract_version: Literal["dataset-version-review.v1alpha1"] = "dataset-version-review.v1alpha1"


class DatasetPageReviewFindingType(_DatasetPageModel):
    code: str = Field(pattern=r"^[A-Z][A-Z0-9_:-]*$", max_length=96)
    label: str = Field(min_length=1, max_length=256)
    allowed_severities: tuple[Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"], ...] = Field(
        min_length=1
    )


class DatasetPageReviewSeverity(_DatasetPageModel):
    code: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
    label: str = Field(min_length=1, max_length=256)
    rank: int = Field(gt=0)


class DatasetPageReviewFindingCatalog(_DatasetPageModel):
    version: str = Field(min_length=1, max_length=128)
    finding_types: tuple[DatasetPageReviewFindingType, ...] = Field(min_length=1)
    severities: tuple[DatasetPageReviewSeverity, ...] = Field(min_length=1)
    note_min_length: int = Field(gt=0)
    note_max_length: int = Field(gt=0)


class DatasetPageReviewCheckTarget(_DatasetPageModel):
    output_revision_id: EpisodeRevisionId
    episode_id: EpisodeId
    streams: tuple[DatasetPageEpisodeStream, ...] = Field(min_length=1)


class DatasetPageReviewChecksCommand(_DatasetPageModel):
    expected_status: Literal["REVIEWING"]


class DatasetPageReviewChecksData(_DatasetPageModel):
    scope: DatasetPageScope
    dataset_id: DatasetId
    output_version_id: DatasetVersionId
    source_draft_id: DraftId
    expected_status: Literal["REVIEWING"] = "REVIEWING"
    review_token: str = Field(min_length=32, max_length=2048)
    review_token_expires_at: datetime
    version_token: str = Field(min_length=16, max_length=256)
    blockers: tuple[DatasetPageBlockedReason, ...] = ()
    finding_catalog: DatasetPageReviewFindingCatalog
    eligible_targets: tuple[DatasetPageReviewCheckTarget, ...] = Field(min_length=1)


class DatasetPageReviewChecksEnvelope(_DatasetPageModel):
    data: DatasetPageReviewChecksData
    meta: DatasetPageMeta


class DatasetPageApproveReviewCommand(_DatasetPageModel):
    expected_status: Literal["REVIEWING"]
    review_token: str = Field(min_length=32, max_length=2048)


class DatasetPageReturnReviewFindingCommand(_DatasetPageModel):
    output_revision_id: EpisodeRevisionId
    episode_stream_id: EpisodeStreamId
    start_ns: DecimalString
    end_ns: DecimalString
    finding_type: str = Field(pattern=r"^[A-Z][A-Z0-9_:-]*$", max_length=96)
    severity: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
    note: str = Field(min_length=1, max_length=8192)


class DatasetPageReturnReviewCommand(_DatasetPageModel):
    expected_status: Literal["REVIEWING"]
    review_token: str = Field(min_length=32, max_length=2048)
    finding_catalog_version: str = Field(min_length=1, max_length=128)
    findings: tuple[DatasetPageReturnReviewFindingCommand, ...] = Field(
        min_length=1, max_length=500
    )


class DatasetPageReviewDecision(_DatasetPageModel):
    id: ReviewDecisionId
    output_version_id: DatasetVersionId
    decision: Literal["APPROVED", "RETURNED"]
    immutable: Literal[True] = True
    created_at: datetime


class DatasetPageReviewFinding(_DatasetPageModel):
    id: ReviewFindingId
    output_revision_id: EpisodeRevisionId
    episode_stream_id: EpisodeStreamId
    start_ns: DecimalString
    end_ns: DecimalString
    finding_type: str = Field(pattern=r"^[A-Z][A-Z0-9_:-]*$", max_length=96)
    severity: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
    note: str = Field(min_length=1, max_length=8192)
    immutable: Literal[True] = True
    created_at: datetime


class DatasetPageAsyncJob(_DatasetPageModel):
    job_id: str = Field(min_length=1, max_length=256)
    job_type: str = Field(min_length=1, max_length=128)
    status: Literal["QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"]
    resource_type: str = Field(min_length=1, max_length=128)
    resource_id: str = Field(min_length=1, max_length=256)
    progress: dict[str, object] | None = None
    result_ref: dict[str, object] | None = None
    error: dict[str, object] | None = None
    created_at: datetime
    updated_at: datetime
    resource_version: DecimalString


class DatasetPageApproveReviewOutputVersion(_DatasetPageModel):
    id: DatasetVersionId
    status: Literal["REVIEWING"] = "REVIEWING"
    version_token: str = Field(min_length=16, max_length=256)


class DatasetPageApproveReviewMutationRecord(_DatasetPageModel):
    scope: DatasetPageScope
    review_decision: DatasetPageReviewDecision
    output_version: DatasetPageApproveReviewOutputVersion
    job: DatasetPageAsyncJob


class DatasetPageApproveReviewResult(_DatasetPageModel):
    review_decision: DatasetPageReviewDecision
    output_version: DatasetPageApproveReviewOutputVersion
    job: DatasetPageAsyncJob
    scope: DatasetPageScope
    request_id: str = Field(min_length=1, max_length=128)
    contract_version: Literal["dataset-version-review.v1alpha1"] = "dataset-version-review.v1alpha1"


class DatasetPageReturnReviewMutationRecord(_DatasetPageModel):
    scope: DatasetPageScope
    review_decision: DatasetPageReviewDecision
    findings: tuple[DatasetPageReviewFinding, ...] = Field(min_length=1)
    review_finding_ids: tuple[ReviewFindingId, ...] = Field(min_length=1)
    output_version_id: DatasetVersionId
    version_token: str = Field(min_length=16, max_length=256)
    successor_draft_id: DraftId
    supersedes_draft_id: DraftId
    returned_from_version_id: DatasetVersionId
    returned_from_review_decision_id: ReviewDecisionId


class DatasetPageReturnReviewOutputVersion(_DatasetPageModel):
    id: DatasetVersionId
    status: Literal["RETURNED"] = "RETURNED"
    version_token: str = Field(min_length=16, max_length=256)


class DatasetPageReturnReviewData(_DatasetPageModel):
    scope: DatasetPageScope
    review_decision: DatasetPageReviewDecision
    findings: tuple[DatasetPageReviewFinding, ...] = Field(min_length=1)
    review_finding_ids: tuple[ReviewFindingId, ...] = Field(min_length=1)
    output_version: DatasetPageReturnReviewOutputVersion
    successor_draft_id: DraftId
    supersedes_draft_id: DraftId
    returned_from_version_id: DatasetVersionId
    returned_from_review_decision_id: ReviewDecisionId


class DatasetPageReturnReviewEnvelope(_DatasetPageModel):
    data: DatasetPageReturnReviewData
    meta: DatasetPageMeta


class DatasetPageDiffJobCommand(_DatasetPageModel):
    compare_to: DatasetVersionId
    snapshot_token: str = Field(min_length=16, max_length=2048)


class DatasetPageAsyncJobMutationRecord(_DatasetPageModel):
    scope: DatasetPageScope
    job: DatasetPageAsyncJob


class DatasetPageJobAccepted(_DatasetPageModel):
    job: DatasetPageAsyncJob
    scope: DatasetPageScope
    request_id: str = Field(min_length=1, max_length=128)
    contract_version: Literal["dataset-version-review.v1alpha1"] = "dataset-version-review.v1alpha1"


class DatasetPageDeletionPreflightCommand(_DatasetPageModel):
    intent: Literal["DELETE"]
    reason: str = Field(min_length=1, max_length=4096)
    expected_etag: str = Field(min_length=3, max_length=256)


class DatasetPageDeletionCheck(_DatasetPageModel):
    check_type: Literal[
        "ACTIVE_REFERENCES",
        "RETENTION",
        "LEGAL_HOLD",
        "PERMISSION",
        "CONCURRENT_JOBS",
        "CURRENT_READY",
        "AUDIT_PROTECTION",
    ]
    passed: bool
    blocked_reasons: tuple[DatasetPageBlockedReason, ...] = ()
    observed_policy_version: str | None = Field(default=None, max_length=256)
    retained_until: datetime | None = None


class DatasetPageDeletionAsyncImpact(_DatasetPageModel):
    object_count: DecimalString
    estimated_bytes: DecimalString
    dependent_projection_count: DecimalString
    requires_async_job: Literal[True] = True


class DatasetPageDeletionPreflight(_DatasetPageModel):
    scope: DatasetPageScope
    resource_type: Literal["DATASET", "DATASET_VERSION"]
    resource_id: str = Field(min_length=1, max_length=256)
    capability_status: Literal["RESERVED_CONDITIONAL"] = "RESERVED_CONDITIONAL"
    executable: Literal[False] = False
    domain_clear: bool
    preflight_token: str = Field(min_length=32, max_length=2048)
    expires_at: datetime
    checks: tuple[DatasetPageDeletionCheck, ...] = Field(min_length=7, max_length=7)
    async_impact: DatasetPageDeletionAsyncImpact
    blocked_reasons: tuple[DatasetPageBlockedReason, ...] = ()
