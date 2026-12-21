"""Base dataset-page wire and list/version summary models for P05."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

DatasetId = Annotated[
    str,
    Field(pattern=r"^dataset_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$"),
]
DatasetVersionId = Annotated[
    str,
    Field(pattern=r"^version_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$"),
]
EpisodeId = Annotated[
    str,
    Field(pattern=r"^episode_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$"),
]
EpisodeRevisionId = Annotated[
    str,
    Field(pattern=r"^revision_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$"),
]
DraftId = Annotated[
    str,
    Field(pattern=r"^draft_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$"),
]
ReviewDecisionId = Annotated[
    str,
    Field(pattern=r"^review_decision_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$"),
]
ReviewFindingId = Annotated[
    str,
    Field(pattern=r"^review_finding_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$"),
]
DecimalString = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]*)$")]
DatasetWorkflowState = Literal["pendingReview", "returned", "actionableDraft"]
DatasetFolderSegment = Annotated[
    str,
    StringConstraints(min_length=1, max_length=128, pattern=r"^[^/\\]+$"),
]
DatasetFolderPath = Annotated[tuple[DatasetFolderSegment, ...], Field(max_length=16)]


class _DatasetPageModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DatasetPageScope(_DatasetPageModel):
    organization_id: str = Field(min_length=1, max_length=128)
    project_id: str = Field(min_length=1, max_length=128)
    region_code: str = Field(min_length=1, max_length=64)


class DatasetPageActor(_DatasetPageModel):
    id: str = Field(min_length=1, max_length=256)
    display_name: str = Field(min_length=1, max_length=256)


class DatasetPageBlockedReason(_DatasetPageModel):
    code: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=1000)


class DatasetPageAllowedAction(_DatasetPageModel):
    action: str = Field(min_length=1, max_length=128)
    allowed: bool
    blocked_reasons: tuple[DatasetPageBlockedReason, ...] = ()


class DatasetPageCurrentReadyVersion(_DatasetPageModel):
    version_id: DatasetVersionId
    display_version: str = Field(min_length=1, max_length=64)
    kind: str = Field(min_length=1, max_length=64)
    status: Literal["READY"] = "READY"
    published_at: datetime
    manifest_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")


class DatasetPageMetadata(_DatasetPageModel):
    """Safe filter facts; source/object locators never enter this projection."""

    robot_model_id: str | None = Field(default=None, min_length=1, max_length=256)
    robot_id: str | None = Field(default=None, min_length=1, max_length=256)
    collection_task_id: str | None = Field(default=None, min_length=1, max_length=128)
    task_code: str | None = Field(default=None, min_length=1, max_length=128)
    task: str | None = Field(default=None, min_length=1, max_length=256)
    scene: str | None = Field(default=None, min_length=1, max_length=256)
    asset_state: str = Field(min_length=1, max_length=64)
    storage_class: str = Field(min_length=1, max_length=64)
    channels: tuple[str, ...] = ()


class DatasetPageRecord(_DatasetPageModel):
    """Internal durable record from which P05 wire projections are derived."""

    scope: DatasetPageScope
    dataset_id: DatasetId
    folder_path: DatasetFolderPath = ()
    name: str = Field(min_length=1, max_length=256)
    description: str = Field(max_length=4096)
    labels: tuple[str, ...] = ()
    availability: str = Field(min_length=1, max_length=64)
    owner: DatasetPageActor
    created_at: datetime
    updated_at: datetime
    activity_at: datetime
    etag: str = Field(min_length=3, max_length=256)
    metadata: DatasetPageMetadata
    episode_count: DecimalString = "0"
    pending_review_version_count: DecimalString = "0"
    returned_version_count: DecimalString = "0"
    actionable_draft_count: DecimalString = "0"
    current_ready_version: DatasetPageCurrentReadyVersion | None = None
    task: str | None = Field(default=None, min_length=1, max_length=256)
    version: str | None = Field(default=None, min_length=1, max_length=64)


class DatasetPageDataset(_DatasetPageModel):
    scope: DatasetPageScope
    dataset_id: DatasetId
    folder_path: DatasetFolderPath = ()
    name: str = Field(min_length=1, max_length=256)
    description: str = Field(max_length=4096)
    labels: tuple[str, ...] = ()
    availability: str = Field(min_length=1, max_length=64)
    owner: DatasetPageActor
    created_at: datetime
    updated_at: datetime
    etag: str = Field(min_length=3, max_length=256)
    allowed_actions: tuple[DatasetPageAllowedAction, ...]


class DatasetPageListItem(_DatasetPageModel):
    scope: DatasetPageScope
    dataset_id: DatasetId
    folder_path: DatasetFolderPath = ()
    collection_task_id: str | None = Field(default=None, min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=256)
    availability: str = Field(min_length=1, max_length=64)
    dataset_created_at: datetime
    dataset_activity_at: datetime
    current_version: DatasetPageCurrentReadyVersion | None = None
    episode_count: DecimalString
    pending_review_version_count: DecimalString
    returned_version_count: DecimalString
    actionable_draft_count: DecimalString
    allowed_actions: tuple[DatasetPageAllowedAction, ...]


class DatasetPageInfo(_DatasetPageModel):
    after: str | None = None
    before: str | None = None
    has_next: bool
    has_previous: bool
    limit: int | None = Field(default=None, ge=1, le=500)
    total_count: DecimalString | None = None


class DatasetPageListEnvelope(_DatasetPageModel):
    items: tuple[DatasetPageListItem, ...]
    page_info: DatasetPageInfo
    snapshot_at: datetime
    snapshot_id: str = Field(min_length=1, max_length=256)
    scope: DatasetPageScope
    request_id: str = Field(min_length=1, max_length=128)
    contract_version: Literal["dataset-version-review.v1alpha1"] = "dataset-version-review.v1alpha1"


class DatasetPageSummary(_DatasetPageModel):
    scope: DatasetPageScope
    dataset_count: DecimalString
    episode_count: DecimalString
    pending_review_version_count: DecimalString
    returned_version_count: DecimalString
    actionable_draft_count: DecimalString
    normalized_filters: dict[str, object]


class DatasetPageFacetValue(_DatasetPageModel):
    value: str = Field(min_length=1, max_length=256)
    count: DecimalString


class DatasetPageFacets(_DatasetPageModel):
    scope: DatasetPageScope
    normalized_filters: dict[str, object]
    robots: tuple[DatasetPageFacetValue, ...] = ()
    robot_models: tuple[DatasetPageFacetValue, ...] = ()
    tasks: tuple[DatasetPageFacetValue, ...] = ()
    tags: tuple[DatasetPageFacetValue, ...] = ()
    scenes: tuple[DatasetPageFacetValue, ...] = ()
    asset_states: tuple[DatasetPageFacetValue, ...] = ()
    storage_classes: tuple[DatasetPageFacetValue, ...] = ()
    channels: tuple[DatasetPageFacetValue, ...] = ()


class DatasetPageCapabilities(_DatasetPageModel):
    scope: DatasetPageScope
    authorization_revision: str = Field(min_length=1, max_length=128)
    allowed_actions: tuple[str, ...] = ()
    blocked_reasons: tuple[DatasetPageBlockedReason, ...] = ()


class DatasetPageMeta(_DatasetPageModel):
    request_id: str = Field(min_length=1, max_length=128)
    trace_id: str = Field(min_length=1, max_length=128)
    correlation_id: str = Field(min_length=1, max_length=128)
    generated_at: datetime
    as_of: datetime | None = None
    projection_version: str = "p05-dataset-registry/v1"
    event_cursor: str | None = None


class DatasetPageDatasetEnvelope(_DatasetPageModel):
    data: DatasetPageDataset
    meta: DatasetPageMeta


class DatasetPageSummaryEnvelope(_DatasetPageModel):
    data: DatasetPageSummary
    meta: DatasetPageMeta


class DatasetPageFacetsEnvelope(_DatasetPageModel):
    data: DatasetPageFacets
    meta: DatasetPageMeta


class DatasetPageCapabilitiesEnvelope(_DatasetPageModel):
    data: DatasetPageCapabilities
    meta: DatasetPageMeta


class CreateDatasetCommand(_DatasetPageModel):
    name: str = Field(min_length=1, max_length=256)
    description: str = Field(max_length=4096)
    labels: tuple[str, ...] = Field(default=(), max_length=64)
    folder_path: DatasetFolderPath = ()


class DatasetPageMutationRecord(_DatasetPageModel):
    dataset: DatasetPageRecord


# P06 keeps the immutable, version-pinned facts alongside P05's user-visible
# Dataset identity.  These types deliberately mirror the strict browser wire
# contract: data source locators, credentials, and raw storage paths are not
# representable here.
class DatasetPageContentReference(_DatasetPageModel):
    reference_type: str = Field(min_length=1, max_length=128)
    reference_id: str = Field(min_length=1, max_length=256)
    reference_version: str = Field(min_length=1, max_length=256)
    sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")


class DatasetPageManifestSummary(_DatasetPageModel):
    manifest_id: str = Field(min_length=1, max_length=256)
    format_version: str = Field(min_length=1, max_length=128)
    canonicalization: str = Field(min_length=1, max_length=256)
    sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    entry_count: DecimalString


class DatasetPageRevisionSnapshotReference(_DatasetPageModel):
    episode_id: EpisodeId
    revision_id: EpisodeRevisionId
    ordinal: int = Field(ge=0)
    content_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")


class DatasetPageContentSnapshot(_DatasetPageModel):
    content_snapshot_id: str = Field(min_length=1, max_length=256)
    content_snapshot_hash: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    revision_refs: tuple[DatasetPageRevisionSnapshotReference, ...] = ()
    schema_ref: DatasetPageContentReference
    robot_model_refs: tuple[DatasetPageContentReference, ...] = ()
    calibration_refs: tuple[DatasetPageContentReference, ...] = ()
    source_manifest_refs: tuple[DatasetPageContentReference, ...] = ()


class DatasetPageVersionIdentity(_DatasetPageModel):
    scope: DatasetPageScope
    dataset_id: DatasetId
    version_id: DatasetVersionId
    display_version: str = Field(min_length=1, max_length=64)
    kind: Literal["RAW", "CLEANED"]
    created_at: datetime
    etag: str = Field(min_length=3, max_length=256)
    version_token: str = Field(min_length=16, max_length=256)
    allowed_actions: tuple[DatasetPageAllowedAction, ...] = ()


class DatasetPageReviewingVersion(DatasetPageVersionIdentity):
    status: Literal["REVIEWING"] = "REVIEWING"
    source_draft_id: DraftId
    delivery_status: str = Field(min_length=1, max_length=64)
    approved_review_decision_id: ReviewDecisionId | None = None


class DatasetPageReturnedVersion(DatasetPageVersionIdentity):
    status: Literal["RETURNED"] = "RETURNED"
    source_draft_id: DraftId
    review_decision_id: ReviewDecisionId
    review_finding_ids: tuple[ReviewFindingId, ...] = Field(min_length=1)
    successor_draft_id: DraftId
    supersedes_draft_id: DraftId
    returned_from_version_id: DatasetVersionId
    returned_from_review_decision_id: ReviewDecisionId


class DatasetPageReadyVersion(DatasetPageVersionIdentity):
    status: Literal["READY"] = "READY"
    published_at: datetime
    content_snapshot: DatasetPageContentSnapshot
    manifest: DatasetPageManifestSummary
    approved_review_decision_id: ReviewDecisionId | None = None


DatasetPageVersion = Annotated[
    DatasetPageReviewingVersion | DatasetPageReturnedVersion | DatasetPageReadyVersion,
    Field(discriminator="status"),
]


class DatasetPageDetailSummary(_DatasetPageModel):
    episode_count: DecimalString
    effective_duration_ns: DecimalString
    source_bytes: DecimalString
    required_physical_bytes: DecimalString
    actual_oss_bytes: DecimalString | None = None
    pending_review_version_count: DecimalString
    returned_version_count: DecimalString
    actionable_draft_count: DecimalString
    calculated_at: datetime
    calculation_state: Literal["CALCULATING", "PARTIAL", "SETTLED", "FAILED"]


class DatasetPageDetailFacts(_DatasetPageModel):
    """Durable, explicitly calculated P06 summary facts for one Dataset."""

    scope: DatasetPageScope
    dataset_id: DatasetId
    summary: DatasetPageDetailSummary


class DatasetPageBootstrapData(_DatasetPageModel):
    scope: DatasetPageScope
    dataset: DatasetPageDataset
    current_ready_version: DatasetPageCurrentReadyVersion | None = None
    working_version_id: DatasetVersionId | None = None
    suggested_version_id: DatasetVersionId | None = None
    summary: DatasetPageDetailSummary


class DatasetPageBootstrapEnvelope(_DatasetPageModel):
    data: DatasetPageBootstrapData
    meta: DatasetPageMeta


class DatasetPageVersionListEnvelope(_DatasetPageModel):
    items: tuple[DatasetPageVersion, ...]
    page_info: DatasetPageInfo
    snapshot_at: datetime
    snapshot_id: str = Field(min_length=1, max_length=256)
    scope: DatasetPageScope
    request_id: str = Field(min_length=1, max_length=128)
    contract_version: Literal["dataset-version-review.v1alpha1"] = "dataset-version-review.v1alpha1"


class DatasetPageVersionSchemaSummary(_DatasetPageModel):
    scope: DatasetPageScope
    dataset_id: DatasetId
    version_id: DatasetVersionId
    schema_snapshot: DatasetPageContentReference
    channel_count: DecimalString | None = None


class DatasetPageVersionSchemaSummaryEnvelope(_DatasetPageModel):
    data: DatasetPageVersionSchemaSummary
    meta: DatasetPageMeta


class DatasetPageSourceProvenance(_DatasetPageModel):
    scope: DatasetPageScope
    dataset_id: DatasetId
    version_id: DatasetVersionId
    storage_region_code: str | None = Field(default=None, min_length=1, max_length=64)
    provenance_id: str = Field(min_length=1, max_length=128)
    upload_id: str = Field(min_length=1, max_length=128)
    source_id: str | None = Field(default=None, min_length=1, max_length=128)
    source_display_name: str | None = Field(default=None, min_length=1, max_length=256)
    source_manifest_id: str = Field(min_length=1, max_length=128)
    source_manifest_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    verified_object_set_hash: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    registered_at: datetime


class DatasetPageSourceProvenanceListEnvelope(_DatasetPageModel):
    items: tuple[DatasetPageSourceProvenance, ...]
    page_info: DatasetPageInfo
    snapshot_at: datetime
    snapshot_id: str = Field(min_length=1, max_length=256)
    scope: DatasetPageScope
    request_id: str = Field(min_length=1, max_length=128)
    contract_version: Literal["dataset-version-review.v1alpha1"] = "dataset-version-review.v1alpha1"


class DatasetPageVersionCapacityFacts(_DatasetPageModel):
    scope: DatasetPageScope
    dataset_id: DatasetId
    version_id: DatasetVersionId
    state: Literal["CALCULATING", "PARTIAL", "SETTLED", "FAILED"]
    source_bytes: DecimalString | None = None
    required_physical_bytes: DecimalString | None = None
    actual_oss_bytes: DecimalString | None = None
    calculated_at: datetime
    basis_revision: str = Field(min_length=1, max_length=256)


class DatasetPageVersionCapacityEnvelope(_DatasetPageModel):
    data: DatasetPageVersionCapacityFacts
    meta: DatasetPageMeta


class DatasetPageEpisodeListItem(_DatasetPageModel):
    scope: DatasetPageScope
    dataset_id: DatasetId
    version_id: DatasetVersionId
    episode_id: EpisodeId
    storage_region_code: str | None = Field(default=None, min_length=1, max_length=64)
    selected_revision: DatasetPageRevisionSnapshotReference
    included: bool
    success_state: str = Field(min_length=1, max_length=64)
    task: str | None = Field(default=None, max_length=256)
    robot_id: str | None = Field(default=None, max_length=256)
    review_status: str | None = Field(default=None, max_length=64)
    review_finding_count: DecimalString | None = None


class DatasetPageEpisodeRecord(DatasetPageEpisodeListItem):
    """Stored filtering/sort facts that are intentionally absent from the public row."""

    started_at: datetime | None = None
    started_at_ns: DecimalString = "0"
    has_finding: bool = False
    change_type: str | None = Field(default=None, max_length=128)


class DatasetPageEpisodeListEnvelope(_DatasetPageModel):
    items: tuple[DatasetPageEpisodeListItem, ...]
    page_info: DatasetPageInfo
    snapshot_at: datetime
    snapshot_id: str = Field(min_length=1, max_length=256)
    scope: DatasetPageScope
    request_id: str = Field(min_length=1, max_length=128)
    contract_version: Literal["dataset-version-review.v1alpha1"] = "dataset-version-review.v1alpha1"


