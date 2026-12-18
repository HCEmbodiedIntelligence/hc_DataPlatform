"""File checkpoint persistence, approval/observation checks, and advance logic."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import stat
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, cast

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import ValidationError

from hc_backup.contracts import canonical_json_bytes

from .planned_migration_contracts import (
    MAX_DOCUMENT_BYTES,
    MIGRATION_STATES,
    MIGRATION_STEPS,
    LoadedMigrationCheckpoint,
    MigrationCheckpointV1,
    MigrationCutoverApprovalSignatureV1,
    MigrationCutoverApprovalV1,
    MigrationObservationSignatureV1,
    MigrationObservationV1,
    MigrationStepPort,
    MigrationStepReceiptV1,
    PlannedMigrationError,
    PlannedMigrationPlanV1,
    VerifiedMigrationApproval,
    _require_utc,
)


class FileMigrationCheckpointStore:
    """Owner-only atomic current checkpoint with predecessor CAS and exact replay."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> LoadedMigrationCheckpoint | None:
        if not self.path.exists() and not self.path.is_symlink():
            return None
        raw = _read_private(self.path, maximum_bytes=MAX_DOCUMENT_BYTES)
        try:
            checkpoint = MigrationCheckpointV1.model_validate(
                _json_object(raw, "MIGRATION_CHECKPOINT")
            )
        except PlannedMigrationError:
            raise
        except ValidationError as exc:
            raise PlannedMigrationError(
                "MIGRATION_CHECKPOINT_INVALID", "the migration checkpoint is invalid"
            ) from exc
        return LoadedMigrationCheckpoint(checkpoint, hashlib.sha256(raw).hexdigest())

    def save(
        self,
        checkpoint: MigrationCheckpointV1,
        *,
        expected_previous_sha256: str | None,
    ) -> LoadedMigrationCheckpoint:
        current = self.load()
        current_sha = current.sha256 if current else None
        if current_sha != expected_previous_sha256:
            raise PlannedMigrationError(
                "MIGRATION_CHECKPOINT_CONFLICT", "the migration checkpoint changed concurrently"
            )
        if checkpoint.previous_checkpoint_sha256 != expected_previous_sha256:
            raise PlannedMigrationError(
                "MIGRATION_CHECKPOINT_CHAIN_INVALID",
                "the migration checkpoint predecessor differs",
            )
        expected_version = 1 if current is None else current.checkpoint.state_version + 1
        if checkpoint.state_version != expected_version:
            raise PlannedMigrationError(
                "MIGRATION_CHECKPOINT_CHAIN_INVALID",
                "the migration checkpoint does not advance exactly one phase",
            )
        if current and not _same_checkpoint_identity(current.checkpoint, checkpoint):
            raise PlannedMigrationError(
                "MIGRATION_CHECKPOINT_CHAIN_INVALID",
                "immutable migration checkpoint identity changed",
            )
        raw = canonical_json_bytes(checkpoint.model_dump(mode="json"))
        parent = _private_directory(self.path.parent)
        temporary = parent / f".{self.path.name}.{os.getpid()}.tmp"
        if temporary.exists() or temporary.is_symlink():
            raise PlannedMigrationError(
                "MIGRATION_CHECKPOINT_CONFLICT", "a checkpoint write is already active"
            )
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb", buffering=0) as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self.path)
            os.chmod(self.path, 0o600)
            directory_descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_descriptor)
            finally:
                os.close(directory_descriptor)
        finally:
            if temporary.exists() and not temporary.is_symlink():
                temporary.unlink()
        return LoadedMigrationCheckpoint(checkpoint, hashlib.sha256(raw).hexdigest())


def advance_planned_migration(
    plan: PlannedMigrationPlanV1,
    approval: VerifiedMigrationApproval,
    *,
    execution_owner_id: str,
    fencing_token: int,
    observation_port: MigrationStepPort,
    checkpoint_store: FileMigrationCheckpointStore,
    now: datetime,
) -> LoadedMigrationCheckpoint:
    """Validate and persist exactly one safe migration phase."""

    _require_utc(now)
    plan_sha256 = hashlib.sha256(canonical_json_bytes(plan.model_dump(mode="json"))).hexdigest()
    _bind_approval(plan, plan_sha256, approval, now=now)
    if not execution_owner_id or fencing_token < 1:
        raise PlannedMigrationError(
            "MIGRATION_EXECUTION_IDENTITY_INVALID", "migration owner or fencing token is invalid"
        )
    loaded = checkpoint_store.load()
    checkpoint = loaded.checkpoint if loaded else None
    if checkpoint is not None:
        if (
            checkpoint.plan_id != plan.plan_id
            or checkpoint.plan_sha256 != plan_sha256
            or checkpoint.migration_id != plan.migration_id
            or checkpoint.operation_id != plan.operation_id
            or checkpoint.approval_id != approval.approval.approval_id
            or checkpoint.approval_sha256 != approval.approval_sha256
            or checkpoint.execution_owner_id != execution_owner_id
            or checkpoint.fencing_token != fencing_token
        ):
            raise PlannedMigrationError(
                "MIGRATION_CHECKPOINT_MISMATCH", "migration checkpoint belongs to another execution"
            )
        if len(checkpoint.completed_steps) == len(MIGRATION_STEPS):
            return cast(LoadedMigrationCheckpoint, loaded)
    expected_step = MIGRATION_STEPS[0 if checkpoint is None else len(checkpoint.completed_steps)]
    observation = observation_port.observe(plan, checkpoint)
    observation_sha = hashlib.sha256(
        canonical_json_bytes(observation.model_dump(mode="json"))
    ).hexdigest()
    if checkpoint and observation.step == checkpoint.completed_steps[-1]:
        if checkpoint.receipts[-1].observation_sha256 == observation_sha:
            return cast(LoadedMigrationCheckpoint, loaded)
        raise PlannedMigrationError(
            "MIGRATION_OBSERVATION_CONFLICT", "replayed observation bytes differ"
        )
    if observation.step != expected_step:
        raise PlannedMigrationError(
            "MIGRATION_STEP_ORDER_INVALID", "migration observation is not the next exact phase"
        )
    receipt = _validate_observation(plan, observation, observation_sha, now=now)
    previous_steps = checkpoint.completed_steps if checkpoint else ()
    previous_receipts = checkpoint.receipts if checkpoint else ()
    completed_steps = (*previous_steps, expected_step)
    receipts = (*previous_receipts, receipt)
    target_writable = expected_step in {"target_writes_enabled", "rollback_window_retained"}
    source_writable = expected_step == "precopy_verified"
    final_sync_done = len(completed_steps) >= MIGRATION_STEPS.index("final_sync_verified") + 1
    write_pause = observation.write_pause_seconds if target_writable else None
    next_checkpoint = MigrationCheckpointV1(
        plan_id=plan.plan_id,
        plan_sha256=plan_sha256,
        migration_id=plan.migration_id,
        operation_id=plan.operation_id,
        approval_id=approval.approval.approval_id,
        approval_sha256=approval.approval_sha256,
        execution_owner_id=execution_owner_id,
        fencing_token=fencing_token,
        state_version=len(completed_steps),
        previous_checkpoint_sha256=loaded.sha256 if loaded else None,
        completed_steps=completed_steps,
        receipts=receipts,
        state=cast(AnyMigrationState, MIGRATION_STATES[len(completed_steps) - 1]),
        updated_at=observation.observed_at,
        source_writes_enabled=source_writable,
        target_writes_enabled=target_writable,
        direct_rollback_allowed=not target_writable,
        reverse_sync_required=target_writable,
        rpo_bytes=0 if final_sync_done else _lsn_lag(observation),
        rpo_seconds=0 if final_sync_done else 1,
        write_pause_seconds=write_pause,
    )
    return checkpoint_store.save(
        next_checkpoint,
        expected_previous_sha256=loaded.sha256 if loaded else None,
    )


AnyMigrationState = Literal[
    "PRECOPY_READY",
    "SOURCE_FENCED",
    "FINAL_SYNCED",
    "TARGET_VERIFIED",
    "TRAFFIC_SWITCHED",
    "TARGET_WRITABLE",
    "ROLLBACK_WINDOW",
]


def verify_migration_cutover_approval(
    plan: PlannedMigrationPlanV1,
    approval_path: Path,
    signature_path: Path,
    *,
    public_key: Ed25519PublicKey,
    now: datetime,
) -> VerifiedMigrationApproval:
    _require_utc(now)
    approval_raw = _read_private(approval_path, maximum_bytes=MAX_DOCUMENT_BYTES)
    signature_raw = _read_private(signature_path, maximum_bytes=64 * 1024)
    try:
        approval = MigrationCutoverApprovalV1.model_validate(
            _json_object(approval_raw, "MIGRATION_APPROVAL")
        )
        signature = MigrationCutoverApprovalSignatureV1.model_validate(
            _json_object(signature_raw, "MIGRATION_APPROVAL_SIGNATURE")
        )
    except PlannedMigrationError:
        raise
    except ValidationError as exc:
        raise PlannedMigrationError(
            "MIGRATION_APPROVAL_INVALID", "the migration approval is invalid"
        ) from exc
    approval_sha = hashlib.sha256(approval_raw).hexdigest()
    public_raw = public_key.public_bytes_raw()
    fingerprint = hashlib.sha256(public_raw).hexdigest()
    if (
        fingerprint != plan.trusted_cutover_approval_key_sha256
        or approval.approval_key_sha256 != fingerprint
        or signature.approval_key_sha256 != fingerprint
        or signature.approval_sha256 != approval_sha
    ):
        raise PlannedMigrationError(
            "MIGRATION_APPROVAL_KEY_MISMATCH", "migration approval trust binding differs"
        )
    try:
        encoded = signature.signature_base64url
        decoded = base64.urlsafe_b64decode(encoded + "==")
        if len(decoded) != 64:
            raise ValueError("invalid signature length")
        public_key.verify(decoded, approval_raw)
    except (InvalidSignature, ValueError, binascii.Error) as exc:
        raise PlannedMigrationError(
            "MIGRATION_APPROVAL_SIGNATURE_INVALID", "migration approval signature is invalid"
        ) from exc
    verified = VerifiedMigrationApproval(
        approval=approval,
        approval_sha256=approval_sha,
        signature_sha256=hashlib.sha256(signature_raw).hexdigest(),
    )
    plan_sha = hashlib.sha256(canonical_json_bytes(plan.model_dump(mode="json"))).hexdigest()
    _bind_approval(plan, plan_sha, verified, now=now)
    return verified


def load_planned_migration_plan(path: Path) -> PlannedMigrationPlanV1:
    raw = _read_private(path, maximum_bytes=MAX_DOCUMENT_BYTES)
    try:
        return PlannedMigrationPlanV1.model_validate(_json_object(raw, "MIGRATION_PLAN"))
    except PlannedMigrationError:
        raise
    except ValidationError as exc:
        raise PlannedMigrationError(
            "MIGRATION_PLAN_INVALID", "the planned migration document is invalid"
        ) from exc


def load_migration_observation(path: Path) -> MigrationObservationV1:
    raw = _read_private(path, maximum_bytes=MAX_DOCUMENT_BYTES)
    try:
        return MigrationObservationV1.model_validate(_json_object(raw, "MIGRATION_OBSERVATION"))
    except PlannedMigrationError:
        raise
    except ValidationError as exc:
        raise PlannedMigrationError(
            "MIGRATION_OBSERVATION_INVALID", "the migration observation is invalid"
        ) from exc


def verify_migration_observation_files(
    plan: PlannedMigrationPlanV1,
    observation_path: Path,
    signature_path: Path,
    *,
    public_key: Ed25519PublicKey,
) -> MigrationObservationV1:
    observation_raw = _read_private(observation_path, maximum_bytes=MAX_DOCUMENT_BYTES)
    signature_raw = _read_private(signature_path, maximum_bytes=64 * 1024)
    try:
        observation = MigrationObservationV1.model_validate(
            _json_object(observation_raw, "MIGRATION_OBSERVATION")
        )
        signature = MigrationObservationSignatureV1.model_validate(
            _json_object(signature_raw, "MIGRATION_OBSERVATION_SIGNATURE")
        )
    except PlannedMigrationError:
        raise
    except ValidationError as exc:
        raise PlannedMigrationError(
            "MIGRATION_OBSERVATION_INVALID", "the migration observation is invalid"
        ) from exc
    fingerprint = hashlib.sha256(public_key.public_bytes_raw()).hexdigest()
    observation_sha = hashlib.sha256(observation_raw).hexdigest()
    if (
        fingerprint != plan.trusted_observer_key_sha256
        or observation.observer_key_sha256 != fingerprint
        or signature.observer_key_sha256 != fingerprint
        or signature.observation_sha256 != observation_sha
    ):
        raise PlannedMigrationError(
            "MIGRATION_OBSERVER_KEY_MISMATCH", "migration observer trust binding differs"
        )
    try:
        decoded = base64.urlsafe_b64decode(signature.signature_base64url + "==")
        if len(decoded) != 64:
            raise ValueError("invalid signature length")
        public_key.verify(decoded, observation_raw)
    except (InvalidSignature, ValueError, binascii.Error) as exc:
        raise PlannedMigrationError(
            "MIGRATION_OBSERVATION_SIGNATURE_INVALID",
            "migration observation signature is invalid",
        ) from exc
    return observation


def _validate_observation(
    plan: PlannedMigrationPlanV1,
    observation: MigrationObservationV1,
    observation_sha: str,
    *,
    now: datetime,
) -> MigrationStepReceiptV1:
    if (
        observation.observed_at > now
        or now - observation.observed_at > _seconds(plan.maximum_observation_age_seconds)
        or now >= plan.expires_at
    ):
        raise PlannedMigrationError(
            "MIGRATION_OBSERVATION_TIME_INVALID",
            "migration observation is future, stale, or the plan expired",
        )
    if (
        observation.migration_id != plan.migration_id
        or observation.plan_id != plan.plan_id
        or observation.source_release_identity_sha256 != plan.source.release_identity_sha256
        or observation.target_release_identity_sha256 != plan.target.release_identity_sha256
        or observation.observer_key_sha256 != plan.trusted_observer_key_sha256
        or observation.postgresql_major != plan.expected_postgresql_major
        or observation.source_postgresql_system_identifier
        != observation.target_postgresql_system_identifier
    ):
        raise PlannedMigrationError(
            "MIGRATION_OBSERVATION_IDENTITY_MISMATCH",
            "migration observation identities differ from the exact plan",
        )
    step = observation.step
    lag = _lsn_lag(observation)
    objects_equal = (
        observation.source_object_count == observation.target_object_count
        and observation.source_object_bytes == observation.target_object_bytes
        and observation.source_object_inventory_sha256 == observation.target_object_inventory_sha256
    )
    object_inventory_matches_plan = (
        objects_equal and observation.source_object_bytes == plan.actual_referenced_bytes
    )
    temporal_equal = (
        observation.source_temporal_inventory_sha256 == observation.target_temporal_inventory_sha256
    )
    target_writable_step = step in {"target_writes_enabled", "rollback_window_retained"}
    if (
        not target_writable_step
        and observation.target_postgresql_timeline != observation.source_postgresql_timeline
    ) or (
        target_writable_step
        and observation.target_postgresql_timeline <= observation.source_postgresql_timeline
    ):
        raise PlannedMigrationError(
            "MIGRATION_POSTGRESQL_TIMELINE_INVALID",
            "PostgreSQL timelines do not prove replica continuity and target promotion",
        )
    if step == "precopy_verified":
        capacity = observation.capacity
        required_precopy_bytes = (
            0 if plan.object_migration_mode == "reuse_external" else plan.actual_referenced_bytes
        )
        portable_evidence_valid = (
            observation.portable_package_encrypted
            and (
                (plan.actual_referenced_bytes == 0 and observation.portable_package_part_count == 0)
                or (
                    plan.actual_referenced_bytes > 0 and observation.portable_package_part_count > 0
                )
            )
            and observation.portable_package_inventory_sha256
            == observation.source_object_inventory_sha256
        )
        if plan.object_migration_mode != "portable":
            portable_evidence_valid = (
                not observation.portable_package_encrypted
                and observation.portable_package_part_count == 0
                and observation.portable_package_inventory_sha256 is None
            )
        if (
            not observation.source_writes_enabled
            or observation.target_writes_enabled
            or observation.target_read_only_fence is not True
            or observation.target_postgresql_in_recovery is not True
            or lag > plan.maximum_precopy_postgresql_lag_bytes
            or not object_inventory_matches_plan
            or observation.object_replication_pending_count
            or capacity is None
            or capacity.target_usable_capacity_bytes < plan.required_capacity_bytes
            or capacity.measured_precopy_bytes != required_precopy_bytes
            or capacity.measured_precopy_seconds > plan.maximum_precopy_seconds
            or not portable_evidence_valid
        ):
            raise PlannedMigrationError(
                "MIGRATION_PRECOPY_NOT_READY", "online pre-copy evidence does not satisfy the plan"
            )
    elif step == "source_fenced":
        _require_fenced(observation)
        if not observation.target_postgresql_in_recovery:
            raise PlannedMigrationError(
                "MIGRATION_SOURCE_FENCE_INVALID", "target must remain a read-only replica"
            )
    elif step == "final_sync_verified":
        _require_fenced(observation)
        if (
            lag
            or not object_inventory_matches_plan
            or observation.object_replication_pending_count
            or not temporal_equal
            or not observation.target_postgresql_in_recovery
        ):
            raise PlannedMigrationError(
                "MIGRATION_RPO_ZERO_NOT_MET", "final synchronization has non-zero divergence"
            )
    elif step == "target_verified":
        _require_fenced(observation)
        if (
            lag
            or not object_inventory_matches_plan
            or observation.object_replication_pending_count
            or not temporal_equal
            or not observation.target_verification_passed
            or observation.target_verification_sha256 is None
        ):
            raise PlannedMigrationError(
                "MIGRATION_TARGET_VERIFICATION_FAILED", "target read-only verification failed"
            )
    elif step == "traffic_switched":
        _require_fenced(observation)
        if (
            lag
            or not object_inventory_matches_plan
            or observation.object_replication_pending_count
            or not temporal_equal
            or not observation.target_postgresql_in_recovery
            or not observation.target_verification_passed
            or observation.target_verification_sha256 is None
            or not observation.traffic_routes_to_target
            or observation.observed_dns_ttl_seconds is None
            or observation.observed_dns_ttl_seconds > plan.maximum_dns_ttl_seconds
        ):
            raise PlannedMigrationError(
                "MIGRATION_TRAFFIC_SWITCH_UNVERIFIED", "traffic does not resolve to the target"
            )
    elif step == "target_writes_enabled":
        if (
            observation.source_writes_enabled
            or not observation.target_writes_enabled
            or not observation.source_read_only_fence
            or observation.target_read_only_fence
            or observation.source_worker_replicas
            or observation.target_worker_replicas < 1
            or observation.write_pause_seconds is None
            or observation.write_pause_seconds > plan.maximum_write_pause_seconds
            or lag
            or not object_inventory_matches_plan
            or observation.object_replication_pending_count
            or not temporal_equal
            or observation.target_postgresql_in_recovery
            or not observation.traffic_routes_to_target
        ):
            raise PlannedMigrationError(
                "MIGRATION_WRITE_ENABLE_UNSAFE", "target write-enable evidence is unsafe"
            )
    else:
        if (
            observation.source_writes_enabled
            or not observation.target_writes_enabled
            or not observation.source_read_only_fence
            or observation.target_read_only_fence
            or observation.source_worker_replicas
            or observation.target_worker_replicas < 1
            or observation.source_retained_until is None
            or observation.source_retained_until
            < observation.observed_at + _seconds(plan.minimum_rollback_window_seconds)
            or observation.write_pause_seconds is None
            or observation.write_pause_seconds > plan.maximum_write_pause_seconds
            or observation.target_postgresql_in_recovery
            or lag
            or not object_inventory_matches_plan
            or observation.object_replication_pending_count
            or not temporal_equal
            or not observation.traffic_routes_to_target
        ):
            raise PlannedMigrationError(
                "MIGRATION_ROLLBACK_WINDOW_INVALID", "source rollback retention is insufficient"
            )
    target_writable = step in {"target_writes_enabled", "rollback_window_retained"}
    return MigrationStepReceiptV1(
        step=step,
        completed_at=observation.observed_at,
        observer_identity=observation.observer_identity,
        observation_sha256=observation_sha,
        evidence_sha256=observation.evidence_sha256,
        postgresql_cutover_lsn=(
            observation.source_postgresql_lsn
            if step in MIGRATION_STEPS[MIGRATION_STEPS.index("final_sync_verified") :]
            else None
        ),
        object_inventory_sha256=(
            observation.source_object_inventory_sha256 if objects_equal else None
        ),
        write_pause_seconds=observation.write_pause_seconds if target_writable else None,
        source_writes_enabled=step == "precopy_verified",
        target_writes_enabled=target_writable,
        direct_rollback_allowed=not target_writable,
        reverse_sync_required=target_writable,
    )


def _require_fenced(observation: MigrationObservationV1) -> None:
    if (
        observation.source_writes_enabled
        or observation.target_writes_enabled
        or not observation.source_read_only_fence
        or not observation.target_read_only_fence
        or observation.source_worker_replicas
        or observation.target_worker_replicas
        or observation.active_source_writer_count
        or observation.unexpired_source_upload_grant_count
    ):
        raise PlannedMigrationError(
            "MIGRATION_SOURCE_NOT_FENCED", "source or target writer inventory is not fully fenced"
        )


def _bind_approval(
    plan: PlannedMigrationPlanV1,
    plan_sha256: str,
    verified: VerifiedMigrationApproval,
    *,
    now: datetime,
) -> None:
    approval = verified.approval
    if (
        approval.plan_id != plan.plan_id
        or approval.plan_sha256 != plan_sha256
        or approval.migration_id != plan.migration_id
        or approval.operation_id != plan.operation_id
        or approval.source_environment_id != plan.source.environment_id
        or approval.target_environment_id != plan.target.environment_id
        or approval.approval_key_sha256 != plan.trusted_cutover_approval_key_sha256
    ):
        raise PlannedMigrationError(
            "MIGRATION_APPROVAL_MISMATCH", "migration approval differs from the exact plan"
        )
    if now < approval.approved_at or now >= approval.expires_at:
        raise PlannedMigrationError(
            "MIGRATION_APPROVAL_EXPIRED", "migration approval is not currently valid"
        )


def _same_checkpoint_identity(
    previous: MigrationCheckpointV1, current: MigrationCheckpointV1
) -> bool:
    return (
        current.completed_steps[:-1] == previous.completed_steps
        and current.receipts[:-1] == previous.receipts
        and current.plan_id == previous.plan_id
        and current.plan_sha256 == previous.plan_sha256
        and current.migration_id == previous.migration_id
        and current.operation_id == previous.operation_id
        and current.approval_id == previous.approval_id
        and current.approval_sha256 == previous.approval_sha256
        and current.execution_owner_id == previous.execution_owner_id
        and current.fencing_token == previous.fencing_token
    )


def _lsn_integer(value: str) -> int:
    high, low = value.split("/", 1)
    return (int(high, 16) << 32) + int(low, 16)


def _lsn_lag(observation: MigrationObservationV1) -> int:
    source = _lsn_integer(observation.source_postgresql_lsn)
    target = _lsn_integer(observation.target_postgresql_replay_lsn)
    if target > source:
        raise PlannedMigrationError(
            "MIGRATION_POSTGRESQL_LSN_INVALID", "target replay LSN is ahead of source coordinate"
        )
    return source - target




def _seconds(value: int) -> timedelta:
    return timedelta(seconds=value)


def _private_directory(path: Path) -> Path:
    try:
        absolute = path.absolute()
        resolved = path.resolve(strict=True)
        metadata = resolved.stat()
    except (FileNotFoundError, OSError) as exc:
        raise PlannedMigrationError(
            "MIGRATION_DOCUMENT_UNAVAILABLE", "migration directory is unavailable"
        ) from exc
    if (
        resolved != absolute
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_mode & 0o077
        or metadata.st_uid != os.geteuid()
    ):
        raise PlannedMigrationError(
            "MIGRATION_PRIVATE_PATH_INVALID", "migration directory must be owner-only"
        )
    return resolved


def _read_private(path: Path, *, maximum_bytes: int) -> bytes:
    try:
        resolved = path.resolve(strict=True)
        metadata = resolved.stat()
    except (FileNotFoundError, OSError) as exc:
        raise PlannedMigrationError(
            "MIGRATION_DOCUMENT_UNAVAILABLE", "migration document is unavailable"
        ) from exc
    if (
        resolved != path.absolute()
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_mode & 0o077
        or metadata.st_uid != os.geteuid()
        or metadata.st_size < 2
        or metadata.st_size > maximum_bytes
    ):
        raise PlannedMigrationError(
            "MIGRATION_PRIVATE_PATH_INVALID", "migration document is not owner-only regular data"
        )
    return resolved.read_bytes()


def _json_object(raw: bytes, label: str) -> Mapping[str, object]:
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_json_object)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise PlannedMigrationError(f"{label}_INVALID", "migration document is malformed") from exc
    if not isinstance(value, Mapping):
        raise PlannedMigrationError(f"{label}_INVALID", "migration document must be an object")
    return cast(Mapping[str, object], value)




def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result
