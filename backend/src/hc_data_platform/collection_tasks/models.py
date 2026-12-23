from __future__ import annotations

import hashlib
from datetime import date, datetime, timezone
from enum import Enum
from typing import Annotated, Literal, cast

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from hc_data_platform.capture_schemes.references import SetTaskPlan

from .captures import CaptureCounts

Identifier = Annotated[
    str,
    StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$"),
]
TaskCode = Annotated[str, StringConstraints(pattern=r"^[0-9]{8}$")]
DatasetIdentifier = Annotated[
    str,
    StringConstraints(
        min_length=10,
        max_length=104,
        pattern=r"^dataset_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$",
    ),
]


def dataset_id_for_collection_task(
    organization_id: str,
    project_id: str,
    collection_task_id: str,
) -> str:
    """Return the region-independent Dataset identity owned by one collection task."""

    canonical_identity = "\x1f".join((organization_id, project_id, collection_task_id))
    digest = hashlib.sha256(canonical_identity.encode("utf-8")).hexdigest()[:32]
    return f"dataset_task_{digest}"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _omitted_text() -> str:
    """PATCH omission sentinel that remains non-null in the public JSON Schema."""

    return cast(str, None)


class CollectionTaskStatus(str, Enum):
    ACTIVE = "ACTIVE"
    CLOSED = "CLOSED"
    CANCELLED = "CANCELLED"


class QcOutcome(str, Enum):
    PASS = "PASS"
    RISK = "RISK"
    REJECT = "REJECT"


class CollectionTaskPackageState(str, Enum):
    """One received package's current path toward a browsable Episode."""

    PENDING_QC = "PENDING_QC"
    PROCESSING = "PROCESSING"
    PUBLISHED = "PUBLISHED"
    QUALITY_RISK = "QUALITY_RISK"
    QUALITY_REJECTED = "QUALITY_REJECTED"
    TECHNICAL_FAILED = "TECHNICAL_FAILED"
    CANCELLED = "CANCELLED"
    RETRY_PENDING = "RETRY_PENDING"
    DATASET_MISMATCH = "DATASET_MISMATCH"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SkuQuotaItem(StrictModel):
    """Structured SKU-level episode target quota within a collection task."""

    sku: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    target_episodes: int = Field(gt=0, le=1_000_000)
    notes: str = Field(default="", max_length=500)


def resolve_tasks_parquet_instruction(
    *,
    model_instruction_en: str = "",
    model_instruction_zh: str = "",
    description: str = "",
    name: str = "",
    preferred_lang: Literal["en", "zh"] = "en",
) -> str:
    """Pick the canonical single-string instruction written to meta/tasks.parquet."""
    order = (
        (model_instruction_zh, model_instruction_en, description, name)
        if preferred_lang == "zh"
        else (model_instruction_en, model_instruction_zh, description, name)
    )
    for candidate in order:
        cleaned = (candidate or "").strip()
        if cleaned:
            return cleaned
    return ""


def format_bilingual_task_instruction(
    *,
    model_instruction_en: str = "",
    model_instruction_zh: str = "",
    description: str = "",
    name: str = "",
) -> str:
    """Combine ZH/EN model instructions for VLM QC prompts without duplication."""
    zh = (model_instruction_zh or "").strip()
    en = (model_instruction_en or "").strip()
    if zh and en:
        return f"{zh} / {en}"
    return zh or en or (description or "").strip() or (name or "").strip()


class CollectionTarget(StrictModel):
    """Optional, explicit task target & truth-source quotas.

    A task may intentionally have no target (for exploratory collection), but a supplied
    target must define at least one positive goal, SKU quota, A-Recovery target ratio,
    or scene/calibration fingerprint. Attainment is read-only and never changes state.
    """

    package_count: int | None = Field(default=None, gt=0)
    duration_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    sku_quotas: tuple[SkuQuotaItem, ...] = Field(default=(), max_length=200)
    a_recovery_target_ratio: float | None = Field(
        default=None, ge=0.0, le=1.0, allow_inf_nan=False
    )
    scene_fingerprint: str | None = Field(default=None, max_length=256)

    @model_validator(mode="after")
    def has_a_goal(self) -> CollectionTarget:
        if self.scene_fingerprint is not None:
            cleaned = self.scene_fingerprint.strip()
            object.__setattr__(self, "scene_fingerprint", cleaned or None)
        seen_skus: set[str] = set()
        for item in self.sku_quotas:
            key = item.sku.casefold()
            if key in seen_skus:
                raise ValueError(f"duplicate SKU in sku_quotas: {item.sku}")
            seen_skus.add(key)
        if (
            self.package_count is None
            and self.duration_seconds is None
            and not self.sku_quotas
            and self.a_recovery_target_ratio is None
            and not self.scene_fingerprint
        ):
            raise ValueError(
                "a collection target must define package_count, duration_seconds, "
                "sku_quotas, a_recovery_target_ratio, or scene_fingerprint"
            )
        return self


def _upload_day(value: str) -> str:
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("expected YYYY-MM-DD")
    return value


UploadDayNotes = dict[
    Annotated[str, AfterValidator(_upload_day)],
    Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)],
]


class CreateCollectionTask(StrictModel):
    # Optional when omitted, but explicit JSON null is invalid.
    dataset_id: DatasetIdentifier = Field(default_factory=_omitted_text)
    name: str = Field(min_length=1, max_length=200)
    type: str = Field(default="", max_length=100, description="任务分类，留空表示未分类。")
    scenario: str = Field(min_length=1, max_length=200)
    collection_description: str = Field(default_factory=str, max_length=2000)
    upload_day_notes: UploadDayNotes = Field(default_factory=dict)
    description: str = Field(default="", max_length=10_000)
    model_instruction_zh: str = Field(default="", max_length=2000)
    model_instruction_en: str = Field(default="", max_length=2000)
    qc_criteria: str = Field(default="", max_length=10_000)
    parent_task_spec_id: Identifier | None = None
    target: CollectionTarget | None = None
    quality_threshold: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    governance: CollectionTaskGovernance | None = None
    capture_plan: SetTaskPlan | None = None

    @model_validator(mode="after")
    def new_plan_revision(self) -> CreateCollectionTask:
        if self.capture_plan is not None and self.capture_plan.expected_revision != 0:
            raise ValueError("a new task capture plan must start at expected_revision 0")
        return self


class UpdateCollectionTask(StrictModel):
    # A non-null annotation with a None omission default makes PATCH fields optional
    # while keeping explicit JSON null invalid in both validation and OpenAPI.
    dataset_id: DatasetIdentifier = Field(default_factory=_omitted_text)
    name: str = Field(default_factory=_omitted_text, min_length=1, max_length=200)
    type: str = Field(
        default_factory=_omitted_text, max_length=100, description="任务分类，空字符串可清除分类。"
    )
    scenario: str = Field(default_factory=_omitted_text, min_length=1, max_length=200)
    collection_description: str = Field(default_factory=_omitted_text, max_length=2000)
    upload_day_notes: UploadDayNotes = Field(default_factory=dict)
    description: str = Field(default_factory=_omitted_text, max_length=10_000)
    model_instruction_zh: str = Field(default_factory=_omitted_text, max_length=2000)
    model_instruction_en: str = Field(default_factory=_omitted_text, max_length=2000)
    qc_criteria: str = Field(default_factory=_omitted_text, max_length=10_000)
    parent_task_spec_id: Identifier | None = None
    target: CollectionTarget | None = None
    quality_threshold: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)


class CollectionTask(StrictModel):
    schema_version: str = Field(default="1", pattern=r"^1$")
    collection_task_id: Identifier
    organization_id: Identifier
    project_id: Identifier
    dataset_id: DatasetIdentifier
    task_code: TaskCode
    name: str
    type: str
    scenario: str
    collection_description: str = Field(default_factory=str, max_length=2000)
    upload_day_notes: UploadDayNotes = Field(default_factory=dict)
    description: str
    model_instruction_zh: str = ""
    model_instruction_en: str = ""
    qc_criteria: str = ""
    parent_task_spec_id: Identifier | None = None
    target: CollectionTarget | None
    quality_threshold: float | None = Field(ge=0, le=1, allow_inf_nan=False)
    governance: CollectionTaskGovernance | None = None
    status: CollectionTaskStatus


class CollectionTaskPage(StrictModel):
    items: tuple[CollectionTask, ...]
    next_cursor: str | None = None


class CollectionTaskRatio(StrictModel):
    numerator: int = Field(ge=0)
    denominator: int = Field(ge=0)
    value: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)



AcceptanceStage = Literal["PILOT_FULL", "PRODUCTION_SAMPLING", "ROLLBACK_FULL"]


class CollectionTaskDiversityPolicy(StrictModel):
    max_venues_per_supplier_type: int | None = Field(default=8, ge=1, le=1000)
    variation_batch_size: int | None = Field(default=20, ge=1, le=1000)
    min_background_objects: int | None = Field(default=5, ge=0, le=100)
    disallow_tablecloth_pseudo_variation: bool = True
    disallow_connected_phone_in_frame: bool = True


class CollectionTaskAcceptancePolicy(StrictModel):
    stage: Literal["PILOT_FULL", "PRODUCTION_SAMPLING"] = "PILOT_FULL"
    sampling_ratio: float = Field(default=0.15, gt=0, le=1.0, allow_inf_nan=False)
    min_sample_count: int = Field(default=20, ge=1, le=100_000)
    rollback_pass_rate_threshold: float = Field(default=0.85, ge=0, le=1.0, allow_inf_nan=False)
    pilot_feedback_sla_days: int = Field(default=1, ge=1, le=90)
    production_feedback_sla_days: int = Field(default=3, ge=1, le=90)


class CollectionTaskGovernance(StrictModel):
    diversity: CollectionTaskDiversityPolicy = Field(default_factory=CollectionTaskDiversityPolicy)
    acceptance: CollectionTaskAcceptancePolicy = Field(default_factory=CollectionTaskAcceptancePolicy)


class CollectionTaskAcceptanceSummary(StrictModel):
    configured_stage: Literal["PILOT_FULL", "PRODUCTION_SAMPLING"]
    effective_stage: AcceptanceStage
    rollback_triggered: bool
    sampling_ratio: float = Field(gt=0, le=1.0, allow_inf_nan=False)
    min_sample_count: int = Field(ge=1)
    sampling_target_count: int = Field(ge=0)
    rollback_pass_rate_threshold: float = Field(ge=0, le=1.0, allow_inf_nan=False)
    feedback_sla_days: int = Field(ge=1)
    manual_reviewed_count: int = Field(ge=0)
    manual_approved_count: int = Field(ge=0)
    manual_returned_count: int = Field(ge=0)
    manual_pass_rate: CollectionTaskRatio
    auto_passed_duration_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    manual_approved_duration_seconds: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    effective_billable_duration_seconds: float | None = Field(
        default=None, ge=0, allow_inf_nan=False
    )
    reason_code_counts: dict[str, int] = Field(default_factory=dict)


class CollectionTaskTargetMetricStatus(str, Enum):
    IN_PROGRESS = "IN_PROGRESS"
    MET = "MET"
    EXCEEDED = "EXCEEDED"
    UNKNOWN = "UNKNOWN"


class CollectionTaskAttainmentStatus(str, Enum):
    NOT_CONFIGURED = "NOT_CONFIGURED"
    IN_PROGRESS = "IN_PROGRESS"
    ATTAINED = "ATTAINED"
    EXCEEDED = "EXCEEDED"


class CollectionTaskQualityRequirementStatus(str, Enum):
    NOT_CONFIGURED = "NOT_CONFIGURED"
    PENDING_QC = "PENDING_QC"
    NOT_MET = "NOT_MET"
    MET = "MET"


class CollectionTaskTargetMetric(StrictModel):
    """One configured target with a fact-derived, non-clamped progress ratio."""

    actual: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    target: float = Field(gt=0, allow_inf_nan=False)
    progress: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    status: CollectionTaskTargetMetricStatus


class CollectionTaskAttainment(StrictModel):
    """Explicit attainment rules; never an automatic task-state transition."""

    status: CollectionTaskAttainmentStatus
    package_count: CollectionTaskTargetMetric | None = None
    duration_seconds: CollectionTaskTargetMetric | None = None
    quality_threshold: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    quality_status: CollectionTaskQualityRequirementStatus


class CollectionTaskQcProgress(StrictModel):
    evaluated_count: int = Field(ge=0)
    pass_count: int = Field(ge=0)
    risk_count: int = Field(ge=0)
    reject_count: int = Field(ge=0)
    pending_count: int = Field(ge=0)
    pass_rate: CollectionTaskRatio


class ManifestObservedSources(StrictModel):
    """Read-only identities discovered from committed package Manifests."""

    device_ids: tuple[str, ...] = ()
    camera_ids: tuple[str, ...] = ()
    topic_names: tuple[str, ...] = ()


class CollectionTaskProgress(StrictModel):
    schema_version: str = Field(default="1", pattern=r"^1$")
    collection_task_id: Identifier
    organization_id: Identifier
    project_id: Identifier
    status: CollectionTaskStatus
    as_of: datetime
    received_package_count: int = Field(ge=0)
    captured_duration_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    duration_observed_package_count: int = Field(ge=0)
    duration_unknown_package_count: int = Field(ge=0)
    qc: CollectionTaskQcProgress
    attainment: CollectionTaskAttainment
    captures: CaptureCounts = Field(default_factory=CaptureCounts)
    observed_sources: ManifestObservedSources
    acceptance: CollectionTaskAcceptanceSummary | None = None


class BatchCollectionTaskProgressRequest(StrictModel):
    collection_task_ids: tuple[Identifier, ...] = Field(default=(), max_length=100)


class BatchCollectionTaskProgressResponse(StrictModel):
    schema_version: str = Field(default="1", pattern=r"^1$")
    items: dict[str, CollectionTaskProgress] = Field(default_factory=dict)


class CollectionTaskPackage(StrictModel):
    """Read-only lineage from a committed package to its published Episode, if any."""

    schema_version: str = Field(default="1", pattern=r"^1$")
    data_package_id: str = Field(min_length=1, max_length=256)
    rollout_id: str = Field(min_length=1, max_length=256)
    robot_id: str = Field(min_length=1, max_length=256)
    state: CollectionTaskPackageState
    qc_outcome: QcOutcome | None = None
    workflow_status: str | None = Field(default=None, max_length=128)
    workflow_stage: str | None = Field(default=None, max_length=128)
    error_code: str | None = Field(default=None, max_length=256)
    dataset_id: DatasetIdentifier | None = None
    version_id: str | None = Field(default=None, max_length=128)
    episode_id: str | None = Field(default=None, max_length=128)
    revision_id: str | None = Field(default=None, max_length=128)
    visualizable: bool
    received_at: datetime
    updated_at: datetime


class CollectionTaskPackageList(StrictModel):
    schema_version: str = Field(default="1", pattern=r"^1$")
    collection_task_id: Identifier
    organization_id: Identifier
    project_id: Identifier
    as_of: datetime
    items: tuple[CollectionTaskPackage, ...]


class CollectionTaskRecord(StrictModel):
    collection_task_id: Identifier
    organization_id: Identifier
    project_id: Identifier
    dataset_id: DatasetIdentifier | None = None
    created_by: Identifier | None = None
    task_code: TaskCode | None = None
    name: str
    type: str
    scenario: str
    collection_description: str = Field(default_factory=str, max_length=2000)
    upload_day_notes: UploadDayNotes = Field(default_factory=dict)
    description: str
    model_instruction_zh: str = ""
    model_instruction_en: str = ""
    qc_criteria: str = ""
    parent_task_spec_id: Identifier | None = None
    target: CollectionTarget | None
    quality_threshold: float | None
    governance: CollectionTaskGovernance | None = None
    status: CollectionTaskStatus = CollectionTaskStatus.ACTIVE
    version: int = Field(default=1, ge=1)
    create_fingerprint: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    def public(self) -> CollectionTask:
        if self.task_code is None:
            raise RuntimeError("a persisted collection task must have a task code")
        return CollectionTask(
            collection_task_id=self.collection_task_id,
            organization_id=self.organization_id,
            project_id=self.project_id,
            dataset_id=self.dataset_id
            or dataset_id_for_collection_task(
                self.organization_id,
                self.project_id,
                self.collection_task_id,
            ),
            task_code=self.task_code,
            name=self.name,
            type=self.type,
            scenario=self.scenario,
            description=self.description,
            model_instruction_zh=self.model_instruction_zh,
            model_instruction_en=self.model_instruction_en,
            qc_criteria=self.qc_criteria,
            parent_task_spec_id=self.parent_task_spec_id,
            collection_description=self.collection_description,
            upload_day_notes=self.upload_day_notes,
            target=self.target,
            quality_threshold=self.quality_threshold,
            governance=self.governance,
            status=self.status,
        )


class ProgressFacts(StrictModel):
    captures: CaptureCounts = Field(default_factory=CaptureCounts)
    as_of: datetime
    received_package_count: int = Field(ge=0)
    pass_count: int = Field(ge=0)
    risk_count: int = Field(ge=0)
    reject_count: int = Field(ge=0)
    captured_duration_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    duration_observed_package_count: int = Field(default=0, ge=0)
    duration_unknown_package_count: int = Field(default=0, ge=0)
    device_ids: tuple[str, ...] = ()
    camera_ids: tuple[str, ...] = ()
    topic_names: tuple[str, ...] = ()
    manual_approved_count: int = Field(default=0, ge=0)
    manual_returned_count: int = Field(default=0, ge=0)
    manual_approved_duration_seconds: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    reason_code_counts: dict[str, int] = Field(default_factory=dict)

    @property
    def evaluated_count(self) -> int:
        return self.pass_count + self.risk_count + self.reject_count

    @property
    def pending_count(self) -> int:
        return self.received_package_count - self.evaluated_count

    @model_validator(mode="after")
    def consistent_duration_facts(self) -> ProgressFacts:
        if self.duration_unknown_package_count and self.captured_duration_seconds is not None:
            raise ValueError(
                "captured duration is unknown while an admitted Episode is missing its duration"
            )
        if self.duration_observed_package_count == 0 and self.captured_duration_seconds not in (
            None,
            0,
        ):
            raise ValueError("positive duration requires at least one admitted Episode duration")
        return self
