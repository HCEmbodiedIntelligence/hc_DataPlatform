"""Contracts, schemas, and visibility ports for Temporal backups."""

from __future__ import annotations

import hashlib
import ipaddress
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol, TypeVar, cast
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretBytes,
    SecretStr,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

from hc_backup.contracts import Sha256, canonical_json_bytes, find_plaintext_secret_material

TemporalNamespace = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=255,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$",
    ),
]
TemporalIdentifier = Annotated[
    str,
    StringConstraints(min_length=1, max_length=1024, pattern=r"^[^\x00\r\n]+$"),
]
TemporalVersion = Annotated[
    str,
    StringConstraints(min_length=1, max_length=63, pattern=r"^[A-Za-z0-9][A-Za-z0-9.+_-]*$"),
]
TemporalReference = Annotated[
    str,
    StringConstraints(min_length=1, max_length=1024, pattern=r"^[^\x00\r\n]+$"),
]
TemporalTimestamp = Annotated[
    str,
    StringConstraints(
        pattern=(
            r"^[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
            r"T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
            r"(?:\.[0-9]{1,6})?Z$"
        )
    ),
]

_MAX_POLICY_BYTES = 64 * 1024 * 1024
_STREAM_CHUNK_BYTES = 1024 * 1024
_REFERENCE_SCHEMES = frozenset({"evidence", "runbook", "s3", "https"})
_TARGET = re.compile(r"^(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9][A-Za-z0-9.-]{0,252}):[0-9]{1,5}$")


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TemporalBackupError(RuntimeError):
    """Stable, redacted Temporal backup failure."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class TemporalConnectionConfig(_StrictModel):
    deployment_mode: Literal[
        "external_managed",
        "external_self_hosted",
        "development_only",
        "compose_functional",
    ]
    target: str = Field(min_length=3, max_length=255)
    namespace: TemporalNamespace
    cluster_reference: TemporalReference
    tls_enabled: bool
    api_key: SecretStr | None = None
    server_root_ca_cert: SecretBytes | None = None
    client_certificate: SecretBytes | None = None
    client_private_key: SecretBytes | None = None
    verification_server_name: str | None = Field(default=None, max_length=253)
    rpc_timeout_seconds: int = Field(default=15, ge=1, le=120)
    maximum_schedules: int = Field(default=100_000, ge=1, le=1_000_000)
    maximum_open_workflows: int = Field(default=1_000_000, ge=1, le=5_000_000)
    stability_attempts: int = Field(default=5, ge=2, le=10)
    stability_interval_milliseconds: int = Field(default=100, ge=10, le=1000)

    @model_validator(mode="after")
    def validate_transport(self) -> TemporalConnectionConfig:
        host = _target_host(self.target)
        loopback = _is_loopback(host)
        certificate_pair = (
            self.client_certificate is not None or self.client_private_key is not None
        )
        if certificate_pair and (
            self.client_certificate is None or self.client_private_key is None
        ):
            raise ValueError("Temporal mTLS requires both client certificate and private key")
        if self.deployment_mode == "external_managed":
            if not self.tls_enabled or loopback:
                raise ValueError("external managed Temporal requires non-loopback TLS")
            if self.api_key is None and not certificate_pair:
                raise ValueError("external managed Temporal requires API-key or mTLS identity")
        elif self.deployment_mode in {"development_only", "compose_functional"}:
            if not loopback or self.tls_enabled or self.api_key is not None or certificate_pair:
                raise ValueError("local Temporal must be plaintext loopback without credentials")
        if self.verification_server_name is not None and not self.tls_enabled:
            raise ValueError("a Temporal TLS server name requires TLS")
        _validate_temporal_cluster_reference(self.cluster_reference)
        return self


class TemporalScheduleInventoryRecord(_StrictModel):
    schedule_id: TemporalIdentifier
    workflow_type: TemporalIdentifier
    workflow_id: TemporalIdentifier
    task_queue: TemporalIdentifier
    definition_sha256: Sha256
    paused: bool
    limited_actions: bool
    remaining_actions: int = Field(ge=0)
    running_action_workflow_ids: tuple[TemporalIdentifier, ...]
    next_action_times: tuple[TemporalTimestamp, ...]
    action_count: int = Field(ge=0)
    missed_catchup_count: int = Field(ge=0)
    skipped_overlap_count: int = Field(ge=0)
    created_at: TemporalTimestamp
    updated_at: TemporalTimestamp | None

    @model_validator(mode="after")
    def require_sorted_values(self) -> TemporalScheduleInventoryRecord:
        if self.running_action_workflow_ids != tuple(sorted(set(self.running_action_workflow_ids))):
            raise ValueError("running schedule action identifiers must be sorted and unique")
        if self.next_action_times != tuple(sorted(set(self.next_action_times))):
            raise ValueError("next schedule action timestamps must be sorted and unique")
        return self


class TemporalOpenWorkflowInventoryRecord(_StrictModel):
    workflow_id: TemporalIdentifier
    run_id: TemporalIdentifier
    workflow_type: TemporalIdentifier
    task_queue: TemporalIdentifier
    status: Literal["running"] = "running"
    start_time: TemporalTimestamp
    execution_time: TemporalTimestamp | None
    history_length: int = Field(ge=0)
    parent_workflow_id: TemporalIdentifier | None = None
    parent_run_id: TemporalIdentifier | None = None
    root_workflow_id: TemporalIdentifier | None = None
    root_run_id: TemporalIdentifier | None = None


class TemporalInventorySnapshot(_StrictModel):
    namespace: TemporalNamespace
    namespace_identity_sha256: Sha256
    cluster_identity_sha256: Sha256
    service_version: TemporalVersion
    namespace_retention_seconds: int = Field(gt=0, le=10 * 365 * 24 * 60 * 60)
    schedules_supported: Literal[True] = True
    captured_at: TemporalTimestamp
    schedules: tuple[TemporalScheduleInventoryRecord, ...]
    open_workflows: tuple[TemporalOpenWorkflowInventoryRecord, ...]

    @model_validator(mode="after")
    def require_sorted_inventories(self) -> TemporalInventorySnapshot:
        if self.schedules != tuple(sorted(self.schedules, key=lambda item: item.schedule_id)):
            raise ValueError("Temporal schedules must be sorted")
        schedule_ids = [item.schedule_id for item in self.schedules]
        if len(schedule_ids) != len(set(schedule_ids)):
            raise ValueError("Temporal schedule identifiers must be unique")
        if self.open_workflows != tuple(
            sorted(self.open_workflows, key=lambda item: (item.workflow_id, item.run_id))
        ):
            raise ValueError("open Temporal workflows must be sorted")
        workflow_runs = [(item.workflow_id, item.run_id) for item in self.open_workflows]
        if len(workflow_runs) != len(set(workflow_runs)):
            raise ValueError("open Temporal workflow runs must be unique")
        return self


class TemporalProviderRecoveryContract(_StrictModel):
    format_version: Literal["hc-temporal-provider-recovery/v1"] = "hc-temporal-provider-recovery/v1"
    deployment_mode: Literal["external_managed"] = "external_managed"
    provider: str = Field(min_length=1, max_length=127, pattern=r"^[a-z0-9][a-z0-9._-]*$")
    cluster_reference: TemporalReference
    namespace: TemporalNamespace
    expected_cluster_identity_sha256: Sha256
    expected_namespace_identity_sha256: Sha256
    expected_service_version: TemporalVersion
    history_owner: Literal["temporal_operations"] = "temporal_operations"
    history_protection_method: Literal["provider_supported_ha_backup"] = (
        "provider_supported_ha_backup"
    )
    restore_method: Literal["provider_supported_namespace_or_history_restore"] = (
        "provider_supported_namespace_or_history_restore"
    )
    reconnect_method: Literal["platform_read_only_reconcile_then_worker_enable"] = (
        "platform_read_only_reconcile_then_worker_enable"
    )
    internal_database_access: Literal[False] = False
    platform_history_export: Literal[False] = False
    maximum_rpo_seconds: int = Field(gt=0, le=900)
    maximum_rto_seconds: int = Field(gt=0, le=7200)
    protection_reference: TemporalReference
    protection_observed_at: TemporalTimestamp
    evidence_reference: TemporalReference
    evidence_sha256: Sha256
    restore_runbook_reference: TemporalReference
    verified_at: TemporalTimestamp
    valid_until: TemporalTimestamp

    @model_validator(mode="after")
    def validate_references_and_times(self) -> TemporalProviderRecoveryContract:
        _validate_temporal_cluster_reference(self.cluster_reference)
        for value in (
            self.protection_reference,
            self.evidence_reference,
            self.restore_runbook_reference,
        ):
            _validate_opaque_reference(value)
        observed = _parse_timestamp(self.protection_observed_at)
        verified = _parse_timestamp(self.verified_at)
        valid_until = _parse_timestamp(self.valid_until)
        if observed > verified or verified >= valid_until:
            raise ValueError("Temporal recovery evidence timestamps are not ordered")
        return self


class TemporalPolicyDocument(_StrictModel):
    format_version: Literal["hc-temporal-backup-policy/v1"] = "hc-temporal-backup-policy/v1"
    source_environment_id: str = Field(min_length=1, max_length=255)
    deployment_mode: Literal["external_managed"] = "external_managed"
    cluster_reference: TemporalReference
    namespace: TemporalNamespace
    namespace_identity_sha256: Sha256
    cluster_identity_sha256: Sha256
    service_version: TemporalVersion
    namespace_retention_seconds: int = Field(gt=0, le=10 * 365 * 24 * 60 * 60)
    recovery_policy: Literal["provider_supported_ha_backup"] = "provider_supported_ha_backup"
    internal_database_in_business_dump: Literal[False] = False
    workflow_histories_exported_by_platform: Literal[False] = False
    captured_at: TemporalTimestamp
    provider_recovery: TemporalProviderRecoveryContract
    schedules: tuple[TemporalScheduleInventoryRecord, ...]
    open_workflows: tuple[TemporalOpenWorkflowInventoryRecord, ...]
    schedule_inventory_sha256: Sha256
    open_workflow_inventory_sha256: Sha256
    consistency_coordinate: str = Field(pattern=r"^temporal-policy/v1:sha256:[0-9a-f]{64}$")

    @model_validator(mode="after")
    def bind_document(self) -> TemporalPolicyDocument:
        if self.cluster_reference != self.provider_recovery.cluster_reference:
            raise ValueError("Temporal provider contract has a different cluster reference")
        if self.namespace != self.provider_recovery.namespace:
            raise ValueError("Temporal provider contract has a different namespace")
        if (
            self.cluster_identity_sha256 != self.provider_recovery.expected_cluster_identity_sha256
            or self.namespace_identity_sha256
            != self.provider_recovery.expected_namespace_identity_sha256
            or self.service_version != self.provider_recovery.expected_service_version
        ):
            raise ValueError("Temporal provider contract does not bind the live service identity")
        if self.schedules != tuple(sorted(self.schedules, key=lambda item: item.schedule_id)):
            raise ValueError("Temporal schedules must be sorted")
        if any(not item.paused for item in self.schedules):
            raise ValueError("every Temporal schedule must be paused")
        if self.open_workflows != tuple(
            sorted(self.open_workflows, key=lambda item: (item.workflow_id, item.run_id))
        ):
            raise ValueError("open Temporal workflows must be sorted")
        schedule_hash = _inventory_hash(self.schedules)
        workflow_hash = _inventory_hash(self.open_workflows)
        if schedule_hash != self.schedule_inventory_sha256:
            raise ValueError("Temporal schedule inventory hash does not match")
        if workflow_hash != self.open_workflow_inventory_sha256:
            raise ValueError("Temporal open-workflow inventory hash does not match")
        if _policy_coordinate(self) != self.consistency_coordinate:
            raise ValueError("Temporal policy consistency coordinate does not match")
        findings = find_plaintext_secret_material(self.model_dump(mode="json"))
        if findings:
            raise ValueError("Temporal policy contains Secret-shaped material")
        return self


class TemporalPolicySourceArtifact(_StrictModel):
    path: Path
    mode: Literal["snapshot", "portable"]
    media_type: Literal[
        "application/vnd.hc.temporal-policy.v1+json",
        "application/vnd.hc.temporal-policy.v1+json+age",
    ]
    client_side_encryption: Literal["repository_kms_only", "age_x25519_v1"]
    size_bytes: int = Field(gt=0)
    sha256: Sha256

    @model_validator(mode="after")
    def bind_encryption_mode(self) -> TemporalPolicySourceArtifact:
        expected = (
            ("application/vnd.hc.temporal-policy.v1+json+age", "age_x25519_v1")
            if self.mode == "portable"
            else (
                "application/vnd.hc.temporal-policy.v1+json",
                "repository_kms_only",
            )
        )
        if (self.media_type, self.client_side_encryption) != expected:
            raise ValueError("Temporal policy encryption metadata differs from its mode")
        return self


class TemporalPolicyArtifact(TemporalPolicySourceArtifact):
    logical_path: Literal["temporal/policy.json"] = "temporal/policy.json"
    schedule_count: int = Field(ge=0)
    open_workflow_count: int = Field(ge=0)
    schedule_inventory_sha256: Sha256
    open_workflow_inventory_sha256: Sha256
    consistency_coordinate: str = Field(pattern=r"^temporal-policy/v1:sha256:[0-9a-f]{64}$")


class TemporalVerificationReport(_StrictModel):
    policy_sha256: Sha256
    schedule_count: int = Field(ge=0)
    open_workflow_count: int = Field(ge=0)
    schedule_inventory_sha256: Sha256
    open_workflow_inventory_sha256: Sha256
    consistency_coordinate: str = Field(pattern=r"^temporal-policy/v1:sha256:[0-9a-f]{64}$")
    provider_preflight_coordinate: str = Field(
        pattern=r"^temporal-provider-preflight/v1:sha256:[0-9a-f]{64}$"
    )


class TemporalDevelopmentProbeReport(_StrictModel):
    evidence_status: Literal["development_probe_only"] = "development_probe_only"
    internal_database_access: Literal[False] = False
    workflow_histories_read: Literal[False] = False
    namespace: TemporalNamespace
    service_version: TemporalVersion
    schedule_count: int = Field(ge=0)
    open_workflow_count: int = Field(ge=0)
    schedule_inventory_sha256: Sha256
    open_workflow_inventory_sha256: Sha256
    payload_material_exported: Literal[False] = False


class TemporalAdminVisibilityPort(Protocol):
    config: TemporalConnectionConfig

    async def capture_inventory(self) -> TemporalInventorySnapshot: ...

    async def preflight(self, policy: TemporalPolicyDocument) -> str: ...

    async def development_probe(self) -> TemporalDevelopmentProbeReport: ...

T = TypeVar("T")
TemporalVersionAdapter = TypeAdapter(TemporalVersion)


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_json(value: object) -> str:
    return _sha256_bytes(canonical_json_bytes(value))


def _bind_provider_contract(
    contract: TemporalProviderRecoveryContract,
    snapshot: TemporalInventorySnapshot,
    config: TemporalConnectionConfig,
) -> None:
    if (
        contract.cluster_reference != config.cluster_reference
        or contract.namespace != snapshot.namespace
        or contract.expected_cluster_identity_sha256 != snapshot.cluster_identity_sha256
        or contract.expected_namespace_identity_sha256 != snapshot.namespace_identity_sha256
        or contract.expected_service_version != snapshot.service_version
    ):
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_PROVIDER_POLICY_MISMATCH",
            "the provider recovery contract differs from the live Temporal identity",
        )
    captured = _parse_timestamp(snapshot.captured_at)
    observed = _parse_timestamp(contract.protection_observed_at)
    if captured < observed or (captured - observed).total_seconds() > contract.maximum_rpo_seconds:
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_PROVIDER_RPO_EXCEEDED",
            "the provider recovery point exceeds the frozen Temporal RPO",
        )


def _validate_recovery_contract(
    contract: TemporalProviderRecoveryContract,
    now: datetime,
) -> None:
    current = _utc(now)
    verified = _parse_timestamp(contract.verified_at)
    valid_until = _parse_timestamp(contract.valid_until)
    observed = _parse_timestamp(contract.protection_observed_at)
    if verified > current or observed > current or current >= valid_until:
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_PROVIDER_EVIDENCE_EXPIRED",
            "the external Temporal recovery evidence is absent, future-dated, or expired",
        )
    if (current - observed).total_seconds() > contract.maximum_rpo_seconds:
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_PROVIDER_RPO_EXCEEDED",
            "the provider recovery point exceeds the frozen Temporal RPO",
        )


def _inventory_hash(items: Sequence[BaseModel]) -> str:
    return _sha256_json([item.model_dump(mode="json") for item in items])


def _policy_coordinate(document: TemporalPolicyDocument) -> str:
    return _policy_coordinate_from_values(document.model_dump(mode="python"))


def _policy_coordinate_from_values(values: Mapping[str, Any]) -> str:
    provider = values["provider_recovery"]
    provider_value: Mapping[str, Any]
    if isinstance(provider, BaseModel):
        provider_value = provider.model_dump(mode="json")
    else:
        provider_value = cast(Mapping[str, Any], provider)
    material = {
        "source_environment_id": values["source_environment_id"],
        "cluster_reference": values["cluster_reference"],
        "namespace": values["namespace"],
        "namespace_identity_sha256": values["namespace_identity_sha256"],
        "cluster_identity_sha256": values["cluster_identity_sha256"],
        "service_version": values["service_version"],
        "captured_at": values["captured_at"],
        "provider_evidence_sha256": provider_value["evidence_sha256"],
        "protection_reference": provider_value["protection_reference"],
        "protection_observed_at": provider_value["protection_observed_at"],
        "schedule_inventory_sha256": values["schedule_inventory_sha256"],
        "open_workflow_inventory_sha256": values["open_workflow_inventory_sha256"],
    }
    return "temporal-policy/v1:sha256:" + _sha256_json(material)


def _target_host(value: str) -> str:
    if _TARGET.fullmatch(value) is None:
        raise ValueError("Temporal target must be an explicit host and port")
    host, separator, port = value.rpartition(":")
    if not separator or not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError("Temporal target port is invalid")
    return host[1:-1] if host.startswith("[") and host.endswith("]") else host


def _is_loopback(host: str) -> bool:
    lowered = host.lower().rstrip(".")
    if lowered == "localhost" or lowered.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(lowered).is_loopback
    except ValueError:
        return False


def _validate_temporal_cluster_reference(value: str) -> None:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "temporal"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.port is not None
        or parsed.path in {"", "/"}
        or ".." in parsed.path.split("/")
    ):
        raise ValueError("Temporal cluster reference must be a redacted provider identity")


def _validate_opaque_reference(value: str) -> None:
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Temporal recovery reference has an invalid port") from exc
    if (
        parsed.scheme not in _REFERENCE_SCHEMES
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or (port is not None and not 1 <= port <= 65535)
        or parsed.path in {"", "/"}
        or any(part in {".", ".."} for part in parsed.path.split("/"))
    ):
        raise ValueError("Temporal recovery reference is not a safe immutable reference")


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_TIME_INVALID",
            "Temporal recovery evidence timestamps must include a timezone",
        )
    return value.astimezone(timezone.utc)


def _parse_timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.removesuffix("Z") + "+00:00")
    except ValueError as exc:
        raise ValueError("Temporal timestamp is invalid") from exc
    return parsed.astimezone(timezone.utc)
