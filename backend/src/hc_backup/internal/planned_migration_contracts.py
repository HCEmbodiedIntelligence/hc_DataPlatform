"""Schemas, constants, and ports for planned database/storage migrations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal
from typing import Annotated, Literal, Protocol

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from hc_backup.contracts import Identifier, Sha256

PLANNED_MIGRATION_FORMAT: Literal["hc-platform-planned-migration/v1"] = (
    "hc-platform-planned-migration/v1"
)
MIGRATION_CUTOVER_APPROVAL_FORMAT: Literal["hc-platform-migration-cutover-approval/v1"] = (
    "hc-platform-migration-cutover-approval/v1"
)
MIGRATION_CUTOVER_SIGNATURE_FORMAT: Literal[
    "hc-platform-migration-cutover-approval-signature/v1"
] = "hc-platform-migration-cutover-approval-signature/v1"
MIGRATION_OBSERVATION_FORMAT: Literal["hc-platform-migration-observation/v1"] = (
    "hc-platform-migration-observation/v1"
)
MIGRATION_OBSERVATION_SIGNATURE_FORMAT: Literal[
    "hc-platform-migration-observation-signature/v1"
] = "hc-platform-migration-observation-signature/v1"
MIGRATION_CHECKPOINT_FORMAT: Literal["hc-platform-migration-checkpoint/v1"] = (
    "hc-platform-migration-checkpoint/v1"
)

DEFAULT_MIGRATION_HEADROOM_RATIO = 0.30
MAX_WRITE_PAUSE_SECONDS = 30 * 60
MAX_PRECOPY_SECONDS = 24 * 60 * 60
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024

MigrationStep = Literal[
    "precopy_verified",
    "source_fenced",
    "final_sync_verified",
    "target_verified",
    "traffic_switched",
    "target_writes_enabled",
    "rollback_window_retained",
]
MigrationObjectMode = Literal["reuse_external", "copy_referenced", "portable"]
MIGRATION_STEPS: tuple[MigrationStep, ...] = (
    "precopy_verified",
    "source_fenced",
    "final_sync_verified",
    "target_verified",
    "traffic_switched",
    "target_writes_enabled",
    "rollback_window_retained",
)
MIGRATION_STATES = (
    "PRECOPY_READY",
    "SOURCE_FENCED",
    "FINAL_SYNCED",
    "TARGET_VERIFIED",
    "TRAFFIC_SWITCHED",
    "TARGET_WRITABLE",
    "ROLLBACK_WINDOW",
)

PostgresLsn = Annotated[str, StringConstraints(pattern=r"^[0-9A-F]+/[0-9A-F]+$")]
ResourceReference = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z][a-z0-9+.-]*://[^\x00\r\n]+$", max_length=2048),
]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PlannedMigrationError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class MigrationEndpointV1(_StrictModel):
    platform_id: Identifier
    environment_id: Identifier
    instance_id: Identifier
    release_identity_sha256: Sha256
    postgresql_database: Identifier
    object_store_endpoint: ResourceReference
    object_bucket_reference: ResourceReference
    object_prefix: str = Field(min_length=1, max_length=1024)
    temporal_cluster_reference: ResourceReference
    temporal_namespace: Identifier

    @field_validator("object_prefix")
    @classmethod
    def require_safe_prefix(cls, value: str) -> str:
        if (
            value.startswith("/")
            or value.endswith("/")
            or "//" in value
            or ".." in value.split("/")
        ):
            raise ValueError("migration object prefix is not a safe non-root prefix")
        return value


class PlannedMigrationPlanV1(_StrictModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        title="hc-platform-planned-migration/v1",
        json_schema_extra={
            "$id": (
                "https://hc-data-platform.invalid/contracts/"
                "hc-platform-planned-migration-v1.schema.json"
            ),
            "$schema": "https://json-schema.org/draft/2020-12/schema",
        },
    )

    format_version: Literal["hc-platform-planned-migration/v1"] = PLANNED_MIGRATION_FORMAT
    plan_id: Identifier
    migration_id: Identifier
    operation_id: Identifier
    source: MigrationEndpointV1
    target: MigrationEndpointV1
    expected_postgresql_major: int = Field(ge=12, le=99)
    trusted_cutover_approval_key_sha256: Sha256
    trusted_observer_key_sha256: Sha256
    planned_at: AwareDatetime
    expires_at: AwareDatetime
    rpo_target_bytes: Literal[0] = 0
    rpo_target_seconds: Literal[0] = 0
    maximum_write_pause_seconds: int = Field(gt=0, le=MAX_WRITE_PAUSE_SECONDS)
    maximum_dns_ttl_seconds: int = Field(gt=0, le=300)
    maximum_observation_age_seconds: int = Field(gt=0, le=300)
    minimum_rollback_window_seconds: int = Field(ge=3600, le=7 * 24 * 60 * 60)
    object_migration_mode: MigrationObjectMode = "reuse_external"
    actual_referenced_bytes: int = Field(ge=0)
    database_required_bytes: int = Field(ge=0)
    temporary_required_bytes: int = Field(ge=0)
    log_required_bytes: int = Field(ge=0)
    headroom_ratio: float = Field(default=DEFAULT_MIGRATION_HEADROOM_RATIO, ge=0, le=10)
    required_capacity_bytes: int = Field(ge=0)
    portable_encryption_recipient_sha256: Sha256 | None = None
    portable_max_part_bytes: int | None = Field(default=None, gt=0)
    maximum_precopy_seconds: int = Field(gt=0, le=MAX_PRECOPY_SECONDS)
    maximum_precopy_postgresql_lag_bytes: int = Field(ge=0)
    capacity_evidence_required: Literal[True] = True
    source_remains_read_only_during_rollback_window: Literal[True] = True
    direct_rollback_after_target_writes_allowed: Literal[False] = False
    reverse_sync_required_after_target_writes: Literal[True] = True

    @field_validator("planned_at", "expires_at")
    @classmethod
    def require_utc(cls, value: datetime) -> datetime:
        return _require_utc(value)

    @model_validator(mode="after")
    def require_distinct_compatible_endpoints(self) -> PlannedMigrationPlanV1:
        if self.expires_at <= self.planned_at:
            raise ValueError("planned migration validity is empty")
        if (
            self.source.platform_id != self.target.platform_id
            or self.source.environment_id == self.target.environment_id
            or self.source.instance_id == self.target.instance_id
        ):
            raise ValueError("planned migration endpoints are not distinct one-platform targets")
        if self.source.release_identity_sha256 != self.target.release_identity_sha256:
            raise ValueError("planned migration must start on the exact same release identity")
        if self.trusted_cutover_approval_key_sha256 == self.trusted_observer_key_sha256:
            raise ValueError("migration observer and cutover approver duties must be separated")
        source_objects = (
            self.source.object_store_endpoint,
            self.source.object_bucket_reference,
            self.source.object_prefix,
        )
        target_objects = (
            self.target.object_store_endpoint,
            self.target.object_bucket_reference,
            self.target.object_prefix,
        )
        if self.object_migration_mode == "reuse_external":
            if source_objects != target_objects:
                raise ValueError("reuse_external must retain the exact external object location")
        elif source_objects == target_objects:
            raise ValueError("object-copy migration requires a distinct target object location")
        portable_fields_present = (
            self.portable_encryption_recipient_sha256 is not None
            and self.portable_max_part_bytes is not None
        )
        if self.object_migration_mode == "portable" and not portable_fields_present:
            raise ValueError("portable migration requires encrypted object-package configuration")
        if self.object_migration_mode != "portable" and (
            self.portable_encryption_recipient_sha256 is not None
            or self.portable_max_part_bytes is not None
        ):
            raise ValueError("only portable migration may configure an encrypted object package")
        required = calculate_required_capacity_bytes(
            object_migration_mode=self.object_migration_mode,
            actual_referenced_bytes=self.actual_referenced_bytes,
            database_required_bytes=self.database_required_bytes,
            temporary_required_bytes=self.temporary_required_bytes,
            log_required_bytes=self.log_required_bytes,
            headroom_ratio=self.headroom_ratio,
        )
        if self.required_capacity_bytes != required:
            raise ValueError(
                "required migration capacity differs from the dynamic capacity contract"
            )
        return self


class MigrationCutoverApprovalV1(_StrictModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        title="hc-platform-migration-cutover-approval/v1",
        json_schema_extra={
            "$id": (
                "https://hc-data-platform.invalid/contracts/"
                "hc-platform-migration-cutover-approval-v1.schema.json"
            ),
            "$schema": "https://json-schema.org/draft/2020-12/schema",
        },
    )

    format_version: Literal["hc-platform-migration-cutover-approval/v1"] = (
        MIGRATION_CUTOVER_APPROVAL_FORMAT
    )
    approval_id: Identifier
    plan_id: Identifier
    plan_sha256: Sha256
    migration_id: Identifier
    operation_id: Identifier
    source_environment_id: Identifier
    target_environment_id: Identifier
    approver_identity: str = Field(min_length=1, max_length=255)
    approver_role: Literal["migration_cutover_approver"] = "migration_cutover_approver"
    approval_key_sha256: Sha256
    approved_at: AwareDatetime
    expires_at: AwareDatetime
    allow_source_fence: Literal[True] = True
    allow_traffic_switch: Literal[True] = True
    allow_target_write_enable: Literal[True] = True
    allow_source_write_enable: Literal[False] = False
    allow_dual_write: Literal[False] = False
    allow_direct_rollback_after_target_writes: Literal[False] = False

    @field_validator("approved_at", "expires_at")
    @classmethod
    def require_utc(cls, value: datetime) -> datetime:
        return _require_utc(value)

    @model_validator(mode="after")
    def require_nonempty_validity(self) -> MigrationCutoverApprovalV1:
        if self.expires_at <= self.approved_at:
            raise ValueError("migration approval validity is empty")
        return self


class MigrationCutoverApprovalSignatureV1(_StrictModel):
    format_version: Literal["hc-platform-migration-cutover-approval-signature/v1"] = (
        MIGRATION_CUTOVER_SIGNATURE_FORMAT
    )
    algorithm: Literal["Ed25519"] = "Ed25519"
    approval_key_sha256: Sha256
    approval_sha256: Sha256
    signature_base64url: str = Field(pattern=r"^[A-Za-z0-9_-]{86}$")


class MigrationCapacityEvidenceV1(_StrictModel):
    provider_reference: ResourceReference
    evidence_sha256: Sha256
    target_usable_capacity_bytes: int = Field(ge=0)
    measured_precopy_bytes: int = Field(ge=0)
    measured_precopy_seconds: int = Field(ge=0, le=MAX_PRECOPY_SECONDS)
    measured_final_delta_bytes: int = Field(ge=0)
    measured_final_sync_seconds: int = Field(ge=0, le=MAX_WRITE_PAUSE_SECONDS)
    measurement_started_at: AwareDatetime
    measurement_completed_at: AwareDatetime
    production_equivalent_storage: bool = False
    production_equivalent_network: bool = False
    synthetic_or_sparse_bytes: Literal[False] = False

    @field_validator("measurement_started_at", "measurement_completed_at")
    @classmethod
    def require_utc(cls, value: datetime) -> datetime:
        return _require_utc(value)

    @model_validator(mode="after")
    def require_consistent_measurement(self) -> MigrationCapacityEvidenceV1:
        if self.measurement_completed_at <= self.measurement_started_at:
            raise ValueError("migration capacity measurement window is empty")
        elapsed = int((self.measurement_completed_at - self.measurement_started_at).total_seconds())
        if elapsed < self.measured_precopy_seconds:
            raise ValueError("migration capacity measurement duration is inconsistent")
        return self


class MigrationObservationV1(_StrictModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        title="hc-platform-migration-observation/v1",
        json_schema_extra={
            "$id": (
                "https://hc-data-platform.invalid/contracts/"
                "hc-platform-migration-observation-v1.schema.json"
            ),
            "$schema": "https://json-schema.org/draft/2020-12/schema",
        },
    )

    format_version: Literal["hc-platform-migration-observation/v1"] = MIGRATION_OBSERVATION_FORMAT
    migration_id: Identifier
    plan_id: Identifier
    step: MigrationStep
    observed_at: AwareDatetime
    observer_identity: str = Field(min_length=1, max_length=255)
    observer_key_sha256: Sha256
    source_release_identity_sha256: Sha256
    target_release_identity_sha256: Sha256
    postgresql_major: int = Field(ge=12, le=99)
    source_postgresql_system_identifier: int = Field(gt=0)
    target_postgresql_system_identifier: int = Field(gt=0)
    source_postgresql_timeline: int = Field(gt=0)
    target_postgresql_timeline: int = Field(gt=0)
    source_postgresql_lsn: PostgresLsn
    target_postgresql_replay_lsn: PostgresLsn
    target_postgresql_in_recovery: bool
    source_object_count: int = Field(ge=0)
    target_object_count: int = Field(ge=0)
    source_object_bytes: int = Field(ge=0)
    target_object_bytes: int = Field(ge=0)
    source_object_inventory_sha256: Sha256
    target_object_inventory_sha256: Sha256
    object_endpoint_bucket_prefix_verified: Literal[True] = True
    object_key_version_size_hash_verified: Literal[True] = True
    source_object_read_permission_verified: Literal[True] = True
    target_object_read_permission_verified: Literal[True] = True
    object_replication_pending_count: int = Field(ge=0)
    portable_package_encrypted: bool = False
    portable_package_part_count: int = Field(default=0, ge=0)
    portable_package_inventory_sha256: Sha256 | None = None
    source_temporal_inventory_sha256: Sha256
    target_temporal_inventory_sha256: Sha256
    source_writes_enabled: bool
    target_writes_enabled: bool
    source_worker_replicas: int = Field(ge=0)
    target_worker_replicas: int = Field(ge=0)
    active_source_writer_count: int = Field(ge=0)
    unexpired_source_upload_grant_count: int = Field(ge=0)
    source_read_only_fence: bool
    target_read_only_fence: bool
    target_verification_passed: bool = False
    target_verification_sha256: Sha256 | None = None
    traffic_routes_to_target: bool = False
    observed_dns_ttl_seconds: int | None = Field(default=None, gt=0)
    write_pause_seconds: int | None = Field(default=None, ge=0)
    source_retained_until: AwareDatetime | None = None
    capacity: MigrationCapacityEvidenceV1 | None = None
    evidence_sha256: Sha256

    @field_validator("observed_at", "source_retained_until")
    @classmethod
    def require_utc(cls, value: datetime | None) -> datetime | None:
        return None if value is None else _require_utc(value)

    @model_validator(mode="after")
    def reject_dual_write(self) -> MigrationObservationV1:
        if self.source_writes_enabled and self.target_writes_enabled:
            raise ValueError("planned migration can never observe dual writes")
        if (self.target_verification_sha256 is None) != (not self.target_verification_passed):
            raise ValueError("target verification status and evidence differ")
        return self


class MigrationObservationSignatureV1(_StrictModel):
    format_version: Literal["hc-platform-migration-observation-signature/v1"] = (
        MIGRATION_OBSERVATION_SIGNATURE_FORMAT
    )
    algorithm: Literal["Ed25519"] = "Ed25519"
    observer_key_sha256: Sha256
    observation_sha256: Sha256
    signature_base64url: str = Field(pattern=r"^[A-Za-z0-9_-]{86}$")


class MigrationStepReceiptV1(_StrictModel):
    step: MigrationStep
    completed_at: AwareDatetime
    observer_identity: str = Field(min_length=1, max_length=255)
    observation_sha256: Sha256
    evidence_sha256: Sha256
    postgresql_cutover_lsn: PostgresLsn | None = None
    object_inventory_sha256: Sha256 | None = None
    write_pause_seconds: int | None = Field(default=None, ge=0)
    source_writes_enabled: bool
    target_writes_enabled: bool
    direct_rollback_allowed: bool
    reverse_sync_required: bool

    @field_validator("completed_at")
    @classmethod
    def require_utc(cls, value: datetime) -> datetime:
        return _require_utc(value)


class MigrationCheckpointV1(_StrictModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        title="hc-platform-migration-checkpoint/v1",
        json_schema_extra={
            "$id": (
                "https://hc-data-platform.invalid/contracts/"
                "hc-platform-migration-checkpoint-v1.schema.json"
            ),
            "$schema": "https://json-schema.org/draft/2020-12/schema",
        },
    )

    format_version: Literal["hc-platform-migration-checkpoint/v1"] = MIGRATION_CHECKPOINT_FORMAT
    plan_id: Identifier
    plan_sha256: Sha256
    migration_id: Identifier
    operation_id: Identifier
    approval_id: Identifier
    approval_sha256: Sha256
    execution_owner_id: Identifier
    fencing_token: int = Field(gt=0)
    state_version: int = Field(gt=0)
    previous_checkpoint_sha256: Sha256 | None = None
    completed_steps: tuple[MigrationStep, ...]
    receipts: tuple[MigrationStepReceiptV1, ...]
    state: Literal[
        "PRECOPY_READY",
        "SOURCE_FENCED",
        "FINAL_SYNCED",
        "TARGET_VERIFIED",
        "TRAFFIC_SWITCHED",
        "TARGET_WRITABLE",
        "ROLLBACK_WINDOW",
    ]
    updated_at: AwareDatetime
    source_writes_enabled: bool
    target_writes_enabled: bool
    direct_rollback_allowed: bool
    reverse_sync_required: bool
    rpo_bytes: int = Field(ge=0)
    rpo_seconds: int = Field(ge=0)
    write_pause_seconds: int | None = Field(default=None, ge=0)
    restore_verified: Literal[False] = False

    @field_validator("updated_at")
    @classmethod
    def require_utc(cls, value: datetime) -> datetime:
        return _require_utc(value)

    @model_validator(mode="after")
    def require_prefix_and_safety(self) -> MigrationCheckpointV1:
        count = len(self.completed_steps)
        if count < 1 or count > len(MIGRATION_STEPS):
            raise ValueError("migration checkpoint step count is invalid")
        if self.completed_steps != MIGRATION_STEPS[:count]:
            raise ValueError("migration checkpoint steps are not an exact prefix")
        if tuple(item.step for item in self.receipts) != self.completed_steps:
            raise ValueError("migration checkpoint receipts differ from completed steps")
        if self.state != MIGRATION_STATES[count - 1] or self.state_version != count:
            raise ValueError("migration checkpoint state/version differs from its prefix")
        if count == 1 and self.previous_checkpoint_sha256 is not None:
            raise ValueError("first migration checkpoint cannot have a predecessor")
        if count > 1 and self.previous_checkpoint_sha256 is None:
            raise ValueError("advanced migration checkpoint must bind its predecessor")
        if self.source_writes_enabled and self.target_writes_enabled:
            raise ValueError("migration checkpoint cannot allow dual writes")
        target_writable = count >= MIGRATION_STEPS.index("target_writes_enabled") + 1
        if target_writable:
            if (
                self.source_writes_enabled
                or not self.target_writes_enabled
                or self.direct_rollback_allowed
                or not self.reverse_sync_required
                or self.rpo_bytes
                or self.rpo_seconds
                or self.write_pause_seconds is None
                or self.write_pause_seconds > MAX_WRITE_PAUSE_SECONDS
            ):
                raise ValueError("writable target checkpoint violates cutover invariants")
        elif count >= 2 and (self.source_writes_enabled or self.target_writes_enabled):
            raise ValueError("fenced migration checkpoint unexpectedly enables writes")
        return self


@dataclass(frozen=True)
class VerifiedMigrationApproval:
    approval: MigrationCutoverApprovalV1
    approval_sha256: str
    signature_sha256: str


@dataclass(frozen=True)
class LoadedMigrationCheckpoint:
    checkpoint: MigrationCheckpointV1
    sha256: str


class MigrationStepPort(Protocol):
    def observe(
        self,
        plan: PlannedMigrationPlanV1,
        checkpoint: MigrationCheckpointV1 | None,
    ) -> MigrationObservationV1: ...


class StaticMigrationObservationPort:
    def __init__(self, observation: MigrationObservationV1) -> None:
        self._observation = observation

    def observe(
        self,
        plan: PlannedMigrationPlanV1,
        checkpoint: MigrationCheckpointV1 | None,
    ) -> MigrationObservationV1:
        del plan, checkpoint
        return self._observation


def _require_utc(value: datetime) -> datetime:
    if value.utcoffset() != timezone.utc.utcoffset(value):
        raise ValueError("planned migration timestamps must be UTC")
    return value


def calculate_required_capacity_bytes(
    *,
    object_migration_mode: MigrationObjectMode,
    actual_referenced_bytes: int,
    database_required_bytes: int,
    temporary_required_bytes: int,
    log_required_bytes: int,
    headroom_ratio: float,
) -> int:
    """Return the exact mode-specific target capacity without a fixed data floor."""

    if object_migration_mode == "reuse_external":
        return database_required_bytes + temporary_required_bytes + log_required_bytes
    multiplier = Decimal("1") + Decimal(str(headroom_ratio))
    return int(
        (Decimal(actual_referenced_bytes) * multiplier).to_integral_value(rounding=ROUND_CEILING)
    )
