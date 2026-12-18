"""Models, typed identifiers, and write-gate protocol for platform maintenance."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from hc_data_platform.platform_control.maintenance_contract import (
    MaintenanceContractError,
    MaintenanceLeaseV1,
    MaintenanceState,
    WriterPermitV1,
)

LEASE_SECONDS = 30

EnvironmentId = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9._:/-]{0,126}[A-Za-z0-9])?$",
    ),
]
OperationId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
SafeActorId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
PlanDigest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
OperationKind = Literal["BACKUP", "RESTORE", "MIGRATION", "RELEASE", "OTHER"]
WriterKind = Literal[
    "api_command",
    "presigned_upload_grant",
    "outbox_claim",
    "temporal_activity",
    "aligned_media_attempt",
    "maintenance_controller",
    "kubernetes_job",
]
PlatformAuditOutcome = Literal["SUCCEEDED", "DENIED", "FAILED"]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class EnvironmentFence(_StrictModel):
    environment_id: EnvironmentId
    mode: Literal["READ_WRITE", "READ_ONLY_MAINTENANCE"]
    fencing_token: int = Field(gt=0)
    mode_changed_at: datetime
    write_enabled_at: datetime


class MaintenanceOperation(_StrictModel):
    operation_id: OperationId
    environment_id: EnvironmentId
    operation_kind: OperationKind
    plan_digest: PlanDigest
    requested_by: SafeActorId
    state: MaintenanceState
    owner_instance_id: UUID | None
    fencing_token: int | None = Field(default=None, gt=0)
    lease_until: datetime | None
    state_version: int = Field(ge=0)
    reconciliation_passed: bool
    manual_approval_id: SafeActorId | None
    created_at: datetime
    updated_at: datetime

    def lease(self) -> MaintenanceLeaseV1:
        if self.owner_instance_id is None or self.fencing_token is None or self.lease_until is None:
            raise MaintenanceContractError(
                "PLATFORM_MAINTENANCE_NOT_LEASED",
                "the maintenance operation has no active ownership lease",
            )
        return MaintenanceLeaseV1(
            operation_id=self.operation_id,
            environment_id=self.environment_id,
            state=self.state,
            owner_instance_id=str(self.owner_instance_id),
            fencing_token=self.fencing_token,
            lease_until=self.lease_until,
            state_version=self.state_version,
        )


class WriterPermit(_StrictModel):
    permit_id: UUID
    environment_id: EnvironmentId
    operation_id: OperationId | None
    writer_id: SafeActorId
    writer_kind: WriterKind
    fencing_token: int = Field(gt=0)
    lease_until: datetime
    created_at: datetime
    released_at: datetime | None

    def contract(self) -> WriterPermitV1:
        return WriterPermitV1(
            environment_id=self.environment_id,
            writer_id=self.writer_id,
            writer_kind=self.writer_kind,
            fencing_token=self.fencing_token,
            lease_until=self.lease_until,
        )


class WriterInventoryItem(_StrictModel):
    writer_kind: WriterKind
    active_count: int = Field(ge=0)


class PlatformAuditContext(_StrictModel):
    actor_id: SafeActorId
    request_id: SafeActorId
    capability_key: SafeActorId


class PlatformAuditEvent(_StrictModel):
    actor_id: SafeActorId
    action: SafeActorId
    resource_type: SafeActorId
    resource_id: SafeActorId
    request_id: SafeActorId
    outcome: PlatformAuditOutcome
    safe_details: Mapping[str, object] = Field(default_factory=dict)


class MaintenanceWriteGate(Protocol):
    def issue_writer_permit(
        self,
        *,
        environment_id: EnvironmentId,
        writer_id: SafeActorId,
        writer_kind: WriterKind,
        operation_id: OperationId | None = None,
    ) -> WriterPermit: ...

    def assert_writer_permit(self, permit_id: UUID) -> None: ...

    def renew_writer_permit(self, permit_id: UUID) -> WriterPermit: ...

    def retain_writer_permit(self, permit_id: UUID, *, lease_seconds: int) -> WriterPermit: ...

    def release_writer_permit(self, permit_id: UUID) -> None: ...

    def append_platform_audit(self, event: PlatformAuditEvent) -> None: ...
