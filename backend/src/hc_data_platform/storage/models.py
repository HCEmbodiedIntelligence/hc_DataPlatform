from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hc_data_platform.core.pagination import PageInfo

ByteString = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]*)$")]
SignedByteString = Annotated[str, Field(pattern=r"^-?(0|[1-9][0-9]*)$")]


class BusinessCapacityCategory(str, Enum):
    """The only four business-capacity categories exposed by P12."""

    RAW = "RAW"
    ANNOTATION_COMPLETE = "ANNOTATION_COMPLETE"
    PENDING_ANNOTATION = "PENDING_ANNOTATION"
    ISSUE_DATA = "ISSUE_DATA"


class InventoryDisposition(str, Enum):
    PRIMARY = "PRIMARY"
    REPLICA = "REPLICA"
    TEMPORARY = "TEMPORARY"


class ObjectRole(str, Enum):
    RAW = "RAW"
    MANIFEST = "MANIFEST"
    PUBLISHED_MANIFEST = "PUBLISHED_MANIFEST"
    REBUILDABLE_DERIVATIVE = "REBUILDABLE_DERIVATIVE"
    OTHER = "OTHER"

    @property
    def protected(self) -> bool:
        return self in {
            ObjectRole.RAW,
            ObjectRole.MANIFEST,
            ObjectRole.PUBLISHED_MANIFEST,
        }


class CapacityInventoryFact(BaseModel):
    """One provider-reported physical instance in an immutable inventory snapshot.

    Duplicate rows may repeat the same ``physical_instance_id`` with exactly the same
    fields. They are ignored by reconciliation. Replicas use a distinct physical ID but
    share one logical object ID, so the physical and candidate business totals can both be
    reported without counting a business object twice.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    snapshot_id: str = Field(min_length=1, max_length=256)
    project_id: str = Field(min_length=1, max_length=256)
    physical_instance_id: str = Field(min_length=1, max_length=1024)
    logical_object_id: str | None = Field(default=None, max_length=1024)
    physical_bytes: ByteString
    disposition: InventoryDisposition
    business_category: BusinessCapacityCategory | None = None
    object_role: ObjectRole
    observed_at: datetime

    @model_validator(mode="after")
    def validate_business_identity(self) -> CapacityInventoryFact:
        if self.observed_at.tzinfo is None:
            raise ValueError("observed_at must include a timezone")
        if self.disposition is InventoryDisposition.TEMPORARY:
            if self.business_category is not None:
                raise ValueError("temporary inventory cannot enter a business category")
            return self
        if self.logical_object_id is None or self.business_category is None:
            raise ValueError(
                "primary and replica inventory require one logical object and business category"
            )
        return self


class CapacityCategoryTotal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    category: BusinessCapacityCategory
    candidate_bytes: ByteString
    logical_object_count: int = Field(ge=0)


class CapacityReconciliation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    replica_overhead_bytes: ByteString
    replica_instance_count: int = Field(ge=0)
    temporary_bytes: ByteString
    temporary_instance_count: int = Field(ge=0)
    duplicate_inventory_rows_ignored: int = Field(ge=0)
    formula: str = (
        "physical_total_bytes = candidate_business_total_bytes + "
        "replica_overhead_bytes + temporary_bytes"
    )
    balanced: bool


class CapacitySnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    snapshot_id: str
    project_id: str
    observed_at: datetime
    physical_total_bytes: ByteString
    physical_instance_count: int = Field(ge=0)
    candidate_business_total_bytes: ByteString
    candidate_logical_object_count: int = Field(ge=0)
    categories: tuple[CapacityCategoryTotal, ...]
    reconciliation: CapacityReconciliation

    @model_validator(mode="after")
    def validate_categories(self) -> CapacitySnapshot:
        expected = tuple(BusinessCapacityCategory)
        actual = tuple(item.category for item in self.categories)
        if actual != expected:
            raise ValueError("capacity snapshot must contain each fixed category exactly once")
        if sum(int(item.candidate_bytes) for item in self.categories) != int(
            self.candidate_business_total_bytes
        ):
            raise ValueError("category bytes do not reconcile to candidate business total")
        return self


class CapacityHistoryPoint(BaseModel):
    """The latest immutable capacity fact for one UTC calendar day."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    snapshot_id: str = Field(min_length=1, max_length=256)
    observed_at: datetime
    physical_total_bytes: ByteString
    candidate_business_total_bytes: ByteString

    @model_validator(mode="after")
    def validate_observed_at(self) -> CapacityHistoryPoint:
        if self.observed_at.tzinfo is None:
            raise ValueError("observed_at must include a timezone")
        return self


class CapacityGrowth(BaseModel):
    """Exact integer trend over a bounded window, never a client-side estimate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    from_snapshot_id: str = Field(min_length=1, max_length=256)
    from_observed_at: datetime
    to_snapshot_id: str = Field(min_length=1, max_length=256)
    to_observed_at: datetime
    candidate_change_bytes: SignedByteString
    elapsed_seconds: int = Field(ge=1)
    candidate_bytes_per_day: SignedByteString

    @model_validator(mode="after")
    def validate_interval(self) -> CapacityGrowth:
        if self.from_observed_at.tzinfo is None or self.to_observed_at.tzinfo is None:
            raise ValueError("growth timestamps must include a timezone")
        if self.to_observed_at <= self.from_observed_at:
            raise ValueError("growth interval must be positive")
        return self


class CapacityHistory(BaseModel):
    """Bounded project-scoped daily history and an exact business-capacity trend."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str = Field(min_length=1, max_length=256)
    window_start: datetime
    window_end: datetime
    items: tuple[CapacityHistoryPoint, ...] = Field(max_length=31)
    growth: CapacityGrowth | None

    @model_validator(mode="after")
    def validate_window(self) -> CapacityHistory:
        if self.window_start.tzinfo is None or self.window_end.tzinfo is None:
            raise ValueError("history window timestamps must include a timezone")
        if self.window_start > self.window_end:
            raise ValueError("history window start must not exceed end")
        if self.items != tuple(
            sorted(self.items, key=lambda item: (item.observed_at, item.snapshot_id))
        ):
            raise ValueError("history points must be chronological")
        dates = tuple(item.observed_at.astimezone(timezone.utc).date() for item in self.items)
        if len(dates) != len(set(dates)):
            raise ValueError("history must contain at most one capacity fact per UTC day")
        if len(self.items) < 2:
            if self.growth is not None:
                raise ValueError("single-point history must not provide growth")
            return self
        if self.growth is None:
            raise ValueError("multi-point history must provide exact growth")
        first = self.items[0]
        last = self.items[-1]
        if (
            self.growth.from_snapshot_id != first.snapshot_id
            or self.growth.from_observed_at != first.observed_at
            or self.growth.to_snapshot_id != last.snapshot_id
            or self.growth.to_observed_at != last.observed_at
        ):
            raise ValueError("growth endpoints must match history endpoints")
        elapsed_seconds = int((last.observed_at - first.observed_at).total_seconds())
        if self.growth.elapsed_seconds != elapsed_seconds:
            raise ValueError("growth elapsed seconds must match history endpoints")
        candidate_change = int(last.candidate_business_total_bytes) - int(
            first.candidate_business_total_bytes
        )
        if int(self.growth.candidate_change_bytes) != candidate_change:
            raise ValueError("growth change must match history endpoints")
        expected_per_day = abs(candidate_change) * 86_400 // elapsed_seconds
        if candidate_change < 0:
            expected_per_day = -expected_per_day
        if int(self.growth.candidate_bytes_per_day) != expected_per_day:
            raise ValueError("growth daily rate must match history endpoints")
        return self


class CapacityInventoryPage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    snapshot_id: str
    project_id: str
    items: tuple[CapacityInventoryFact, ...]
    page_info: PageInfo


class LifecyclePolicyAction(str, Enum):
    """Lifecycle actions with explicit physical-safety semantics."""

    RETAIN = "RETAIN"
    REVIEW_EXPIRATION = "REVIEW_EXPIRATION"
    ARCHIVE = "ARCHIVE"
    TRANSITION_TO_COLD = "TRANSITION_TO_COLD"
    CLEAN_REBUILDABLE_CACHE = "CLEAN_REBUILDABLE_CACHE"
    CLEAN_PROCESSING_CACHE = "CLEAN_PROCESSING_CACHE"
    CLEAN_RECORDING_PREVIEWS = "CLEAN_RECORDING_PREVIEWS"
    CLEAN_EPISODE_PREVIEWS = "CLEAN_EPISODE_PREVIEWS"
    CLEAN_EXPORT_ARCHIVES = "CLEAN_EXPORT_ARCHIVES"
    CLEAN_PROCESSING_STAGING = "CLEAN_PROCESSING_STAGING"
    CLEAN_MEDIA_STAGING = "CLEAN_MEDIA_STAGING"
    CLEAN_OSS_TEST_COPIES = "CLEAN_OSS_TEST_COPIES"
    CLEAN_INVENTORY_DETAILS = "CLEAN_INVENTORY_DETAILS"
    CLEAN_INVENTORY_HISTORY = "CLEAN_INVENTORY_HISTORY"
    CLEAN_SUPERSEDED_MCAP_BATCHES = "CLEAN_SUPERSEDED_MCAP_BATCHES"

    @property
    def automatic_cache(self) -> bool:
        return self.value.startswith("CLEAN_") and self is not self.CLEAN_REBUILDABLE_CACHE

    @property
    def dangerous(self) -> bool:
        return self.automatic_cache or self is LifecyclePolicyAction.CLEAN_REBUILDABLE_CACHE

    @property
    def physical(self) -> bool:
        return self in {
            LifecyclePolicyAction.ARCHIVE,
            LifecyclePolicyAction.TRANSITION_TO_COLD,
            LifecyclePolicyAction.CLEAN_REBUILDABLE_CACHE,
        }


class LifecyclePolicyState(str, Enum):
    DRAFT = "DRAFT"
    ENABLED = "ENABLED"
    PAUSED = "PAUSED"


class LifecyclePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_id: str = Field(min_length=1, max_length=256)
    project_id: str = Field(min_length=1, max_length=256)
    name: str = Field(min_length=1, max_length=256)
    business_category: BusinessCapacityCategory
    object_role: ObjectRole
    action: LifecyclePolicyAction
    minimum_age_days: int = Field(ge=0, le=36500)
    priority: int = Field(ge=0, le=10000)
    state: LifecyclePolicyState
    version: int = Field(ge=1)
    etag: str
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def protect_immutable_roles(self) -> LifecyclePolicy:
        if (
            self.action.automatic_cache
            and self.action not in {
                LifecyclePolicyAction.CLEAN_INVENTORY_DETAILS,
                LifecyclePolicyAction.CLEAN_SUPERSEDED_MCAP_BATCHES,
            }
            and self.minimum_age_days < 1
        ):
            raise ValueError("automatic cache retention must be at least one day")
        if (
            self.action.automatic_cache
            and self.business_category is not BusinessCapacityCategory.PENDING_ANNOTATION
        ):
            raise ValueError("processing cache policies use the all-ingested-data scope")
        if self.object_role.protected and self.action.dangerous:
            raise ValueError("Raw and Manifest roles cannot be cache-cleanup policy targets")
        if self.action.dangerous and self.object_role is not ObjectRole.REBUILDABLE_DERIVATIVE:
            raise ValueError("cache cleanup is limited to rebuildable derivatives")
        return self


class LifecyclePolicyPage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str
    items: tuple[LifecyclePolicy, ...]
    page_info: PageInfo


class LifecycleAuditEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    audit_id: str
    project_id: str
    policy_id: str
    actor_id: str
    action: str
    before_digest: str | None = None
    after_digest: str | None = None
    request_id: str
    details: dict[str, str | int | bool | None] = Field(default_factory=dict)
    occurred_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class LifecycleAuditPage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str
    items: tuple[LifecycleAuditEvent, ...]
    page_info: PageInfo


class CreateLifecyclePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=256)
    business_category: BusinessCapacityCategory
    object_role: ObjectRole
    action: LifecyclePolicyAction
    minimum_age_days: int = Field(ge=0, le=36500)
    priority: int = Field(ge=0, le=10000)

    @model_validator(mode="after")
    def validate_cleanup_target(self) -> CreateLifecyclePolicy:
        if (
            self.action.automatic_cache
            and self.action not in {
                LifecyclePolicyAction.CLEAN_INVENTORY_DETAILS,
                LifecyclePolicyAction.CLEAN_SUPERSEDED_MCAP_BATCHES,
            }
            and self.minimum_age_days < 1
        ):
            raise ValueError("automatic cache retention must be at least one day")
        if (
            self.action.automatic_cache
            and self.business_category is not BusinessCapacityCategory.PENDING_ANNOTATION
        ):
            raise ValueError("processing cache policies use the all-ingested-data scope")
        if self.action.dangerous and self.object_role is not ObjectRole.REBUILDABLE_DERIVATIVE:
            raise ValueError("cache cleanup is limited to rebuildable derivatives")
        return self


class UpdateLifecyclePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=256)
    business_category: BusinessCapacityCategory
    object_role: ObjectRole
    action: LifecyclePolicyAction
    minimum_age_days: int = Field(ge=0, le=36500)
    priority: int = Field(ge=0, le=10000)

    @model_validator(mode="after")
    def validate_cleanup_target(self) -> UpdateLifecyclePolicy:
        if (
            self.action.automatic_cache
            and self.action not in {
                LifecyclePolicyAction.CLEAN_INVENTORY_DETAILS,
                LifecyclePolicyAction.CLEAN_SUPERSEDED_MCAP_BATCHES,
            }
            and self.minimum_age_days < 1
        ):
            raise ValueError("automatic cache retention must be at least one day")
        if (
            self.action.automatic_cache
            and self.business_category is not BusinessCapacityCategory.PENDING_ANNOTATION
        ):
            raise ValueError("processing cache policies use the all-ingested-data scope")
        if self.action.dangerous and self.object_role is not ObjectRole.REBUILDABLE_DERIVATIVE:
            raise ValueError("cache cleanup is limited to rebuildable derivatives")
        return self


class ProjectCapacitySummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str
    snapshot_id: str
    observed_at: datetime
    physical_total_bytes: ByteString
    candidate_business_total_bytes: ByteString
    categories: tuple[CapacityCategoryTotal, ...]
    balanced: bool


class CapacityPortfolio(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_ids: tuple[str, ...]
    physical_total_bytes: ByteString
    candidate_business_total_bytes: ByteString
    categories: tuple[CapacityCategoryTotal, ...]
    items: tuple[ProjectCapacitySummary, ...]


class PersistentExportItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    object_key: str
    filename: str
    size_bytes: int = Field(ge=0)
    last_modified: datetime
    oss_uri: str


class PersistentExportList(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str
    items: tuple[PersistentExportItem, ...]


class DeletePersistentExportResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str
    object_key: str
    reclaimed_bytes: int = Field(ge=0)


CacheCleanupCategoryKey = Literal[
    "qc_failed",
    "retired_episodes",
    "preview_and_deliveries",
    "processing",
    "superseded_batches",
]


class CacheCleanupCategoryPreview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    category: CacheCleanupCategoryKey
    label: str
    reclaimable_bytes: int = Field(ge=0)
    object_count: int = Field(ge=0)
    item_count: int = Field(ge=0)
    policy_enabled: bool
    minimum_age_days: int | None = Field(default=None, ge=0)
    description: str


class CacheCleanupPreview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str
    generated_at: datetime
    total_reclaimable_bytes: int = Field(ge=0)
    total_object_count: int = Field(ge=0)
    categories: tuple[CacheCleanupCategoryPreview, ...]


class CacheCleanupRunResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str
    executed_at: datetime
    reclaimed_bytes: int = Field(ge=0)
    deleted_objects: int = Field(ge=0)
    retired_episodes_cleaned: int = Field(ge=0)
    audit_events_recorded: int = Field(ge=0)
    duration_ms: int = Field(ge=0)
    summary: str
