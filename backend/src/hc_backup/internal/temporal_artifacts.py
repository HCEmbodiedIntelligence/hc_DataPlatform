"""Temporal encrypted policy/inventory artifact writer and verifier."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, BinaryIO, Literal

from pydantic import ValidationError

from hc_backup.contracts import canonical_json_bytes
from hc_backup.internal.objects_contracts import AgeDecryptedReader, AgeEncryptedWriter
from hc_backup.internal.postgresql_contracts import MaintenanceBackupLease

from .io_helpers import fsync_directory, sha256_file
from .temporal_contracts import (
    _MAX_POLICY_BYTES,
    _STREAM_CHUNK_BYTES,
    TemporalAdminVisibilityPort,
    TemporalBackupError,
    TemporalPolicyArtifact,
    TemporalPolicyDocument,
    TemporalPolicySourceArtifact,
    TemporalProviderRecoveryContract,
    TemporalVerificationReport,
    _bind_provider_contract,
    _inventory_hash,
    _policy_coordinate_from_values,
    _validate_recovery_contract,
)


class TemporalBackupAdapter:
    """Create fenced Temporal recovery-policy artifacts."""

    def __init__(
        self,
        provider: TemporalAdminVisibilityPort,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._provider = provider
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    async def create(
        self,
        *,
        provider_recovery: TemporalProviderRecoveryContract,
        lease: MaintenanceBackupLease,
        lease_verifier: Callable[[MaintenanceBackupLease], None],
        staging_directory: Path,
        mode: Literal["snapshot", "portable"],
        encryptor: AgeEncryptedWriter | None = None,
    ) -> TemporalPolicyArtifact:
        if (mode == "portable") != (encryptor is not None):
            raise TemporalBackupError(
                "BACKUP_TEMPORAL_ENCRYPTION_INVALID",
                "portable Temporal policy requires exactly one age encryptor",
            )
        if self._provider.config.deployment_mode not in {
            "external_managed",
            "compose_functional",
        }:
            code = (
                "BACKUP_TEMPORAL_SELF_HOSTED_NOT_AUTHORIZED"
                if self._provider.config.deployment_mode == "external_self_hosted"
                else "BACKUP_TEMPORAL_DEVELOPMENT_ONLY"
            )
            raise TemporalBackupError(
                code,
                "the configured Temporal mode cannot produce production backup evidence",
            )
        _validate_recovery_contract(provider_recovery, self._clock())
        self._verify_lease(lease, lease_verifier)
        snapshot = await self._provider.capture_inventory()
        self._verify_lease(lease, lease_verifier)
        if any(not item.paused for item in snapshot.schedules):
            raise TemporalBackupError(
                "BACKUP_TEMPORAL_SCHEDULE_NOT_PAUSED",
                "every Temporal schedule must be paused before backup inventory",
            )
        _bind_provider_contract(provider_recovery, snapshot, self._provider.config)
        schedule_hash = _inventory_hash(snapshot.schedules)
        workflow_hash = _inventory_hash(snapshot.open_workflows)
        base = {
            "source_environment_id": lease.environment_id,
            "cluster_reference": self._provider.config.cluster_reference,
            "namespace": snapshot.namespace,
            "namespace_identity_sha256": snapshot.namespace_identity_sha256,
            "cluster_identity_sha256": snapshot.cluster_identity_sha256,
            "service_version": snapshot.service_version,
            "namespace_retention_seconds": snapshot.namespace_retention_seconds,
            "captured_at": snapshot.captured_at,
            "provider_recovery": provider_recovery,
            "schedules": snapshot.schedules,
            "open_workflows": snapshot.open_workflows,
            "schedule_inventory_sha256": schedule_hash,
            "open_workflow_inventory_sha256": workflow_hash,
        }
        coordinate = _policy_coordinate_from_values(base)
        try:
            document = TemporalPolicyDocument(**base, consistency_coordinate=coordinate)
        except (ValueError, ValidationError) as exc:
            raise TemporalBackupError(
                "BACKUP_TEMPORAL_POLICY_INVALID",
                "the captured Temporal inventory violates its strict policy contract",
            ) from exc
        self._verify_lease(lease, lease_verifier)
        staging = _secure_staging(staging_directory)
        temporal_directory = _private_directory(staging, "temporal")
        filename = "policy.json.age" if mode == "portable" else "policy.json"
        destination = temporal_directory / filename
        temporary = temporal_directory / f".{filename}.{os.getpid()}.partial"
        if any(path.exists() or path.is_symlink() for path in (destination, temporary)):
            raise TemporalBackupError(
                "BACKUP_TEMPORAL_ARTIFACT_EXISTS",
                "a Temporal policy artifact already exists",
            )
        published = False
        try:
            writer = (
                encryptor.open(temporary, cwd=temporal_directory)
                if encryptor is not None
                else _private_writer(temporary)
            )
            with writer as stream:
                stream.write(canonical_json_bytes(document.model_dump(mode="json")))
                stream.write(b"\n")
            _publish_no_replace(temporary, destination)
            published = True
            _fsync_directory(temporal_directory)
            _fsync_directory(staging)
        except BaseException:
            with suppress(FileNotFoundError):
                temporary.unlink()
            if published:
                with suppress(FileNotFoundError):
                    destination.unlink()
            raise
        size, digest = _sha256_file(destination)
        return TemporalPolicyArtifact(
            path=destination,
            mode=mode,
            media_type=(
                "application/vnd.hc.temporal-policy.v1+json+age"
                if mode == "portable"
                else "application/vnd.hc.temporal-policy.v1+json"
            ),
            client_side_encryption=(
                "age_x25519_v1" if mode == "portable" else "repository_kms_only"
            ),
            size_bytes=size,
            sha256=digest,
            schedule_count=len(snapshot.schedules),
            open_workflow_count=len(snapshot.open_workflows),
            schedule_inventory_sha256=schedule_hash,
            open_workflow_inventory_sha256=workflow_hash,
            consistency_coordinate=coordinate,
        )

    @staticmethod
    def _verify_lease(
        lease: MaintenanceBackupLease,
        verifier: Callable[[MaintenanceBackupLease], None],
    ) -> None:
        try:
            verifier(lease)
        except TemporalBackupError:
            raise
        except Exception as exc:
            raise TemporalBackupError(
                "BACKUP_TEMPORAL_FENCE_REJECTED",
                "the Temporal backup Job does not own the maintenance fence",
            ) from exc


def load_temporal_policy_document(
    artifact: TemporalPolicySourceArtifact,
    *,
    decryptor: AgeDecryptedReader | None = None,
) -> TemporalPolicyDocument:
    """Strictly load one authenticated policy artifact without provider mutation."""

    _verify_artifact_file(artifact)
    source: AbstractContextManager[BinaryIO]
    if artifact.mode == "portable":
        if decryptor is None:
            raise TemporalBackupError(
                "BACKUP_TEMPORAL_AGE_IDENTITY_REQUIRED",
                "portable Temporal policy verification requires an age identity",
            )
        source = decryptor.open(artifact.path, cwd=artifact.path.parent)
    else:
        if decryptor is not None:
            raise TemporalBackupError(
                "BACKUP_TEMPORAL_ENCRYPTION_INVALID",
                "snapshot Temporal policy must not use an age decryptor",
            )
        source = artifact.path.open("rb")
    try:
        with source as stream:
            payload = _read_bounded(stream, _MAX_POLICY_BYTES)
        value = _strict_json(payload)
        return TemporalPolicyDocument.model_validate(value)
    except TemporalBackupError:
        raise
    except Exception as exc:
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_POLICY_INVALID",
            "the Temporal policy artifact violates its strict contract",
        ) from exc


class TemporalBackupVerifier:
    """Verify the policy artifact and current external-provider preflight."""

    async def verify(
        self,
        artifact: TemporalPolicyArtifact,
        *,
        provider: TemporalAdminVisibilityPort,
        decryptor: AgeDecryptedReader | None = None,
    ) -> TemporalVerificationReport:
        document = load_temporal_policy_document(artifact, decryptor=decryptor)
        if (
            len(document.schedules) != artifact.schedule_count
            or len(document.open_workflows) != artifact.open_workflow_count
            or document.schedule_inventory_sha256 != artifact.schedule_inventory_sha256
            or document.open_workflow_inventory_sha256 != artifact.open_workflow_inventory_sha256
            or document.consistency_coordinate != artifact.consistency_coordinate
        ):
            raise TemporalBackupError(
                "BACKUP_TEMPORAL_RECEIPT_MISMATCH",
                "the Temporal policy differs from its artifact receipt",
            )
        preflight = await provider.preflight(document)
        return TemporalVerificationReport(
            policy_sha256=artifact.sha256,
            schedule_count=len(document.schedules),
            open_workflow_count=len(document.open_workflows),
            schedule_inventory_sha256=document.schedule_inventory_sha256,
            open_workflow_inventory_sha256=document.open_workflow_inventory_sha256,
            consistency_coordinate=document.consistency_coordinate,
            provider_preflight_coordinate=preflight,
        )


def _sha256_file(path: Path) -> tuple[int, str]:
    return sha256_file(path, chunk_bytes=_STREAM_CHUNK_BYTES)


def _secure_staging(path: Path) -> Path:
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except (FileNotFoundError, OSError) as exc:
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_STAGING_UNSAFE",
            "the Temporal backup staging directory is unavailable",
        ) from exc
    if (
        path.is_symlink()
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_STAGING_UNSAFE",
            "the Temporal backup staging directory must be owner-only",
        )
    return resolved


def _private_directory(parent: Path, name: str) -> Path:
    path = parent / name
    with suppress(FileExistsError):
        path.mkdir(mode=0o700)
    resolved = path.resolve(strict=True)
    info = resolved.stat()
    if (
        path.is_symlink()
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_STAGING_UNSAFE",
            "the Temporal artifact directory is unsafe",
        )
    return resolved


def _private_writer(path: Path) -> AbstractContextManager[BinaryIO]:
    @contextmanager
    def writer() -> Iterator[BinaryIO]:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb", buffering=0) as stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())

    return writer()


def _publish_no_replace(temporary: Path, destination: Path) -> None:
    try:
        os.link(temporary, destination, follow_symlinks=False)
    except FileExistsError as exc:
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_ARTIFACT_EXISTS",
            "a Temporal policy artifact already exists",
        ) from exc
    temporary.unlink()


def _fsync_directory(path: Path) -> None:
    fsync_directory(path)


def _read_bounded(stream: IO[bytes], maximum: int) -> bytes:
    payload = stream.read(maximum + 1)
    if not payload or len(payload) > maximum:
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_POLICY_INVALID",
            "the Temporal policy is absent or exceeds its bounded size",
        )
    if stream.read(1):
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_POLICY_INVALID",
            "the Temporal policy exceeds its bounded size",
        )
    return payload


def _strict_json(payload: bytes) -> object:
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                raise TemporalBackupError(
                    "BACKUP_TEMPORAL_POLICY_INVALID",
                    "the Temporal policy contains duplicate JSON members",
                )
            result[key] = value
        return result

    try:
        return json.loads(payload, object_pairs_hook=pairs)
    except TemporalBackupError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_POLICY_INVALID",
            "the Temporal policy is malformed JSON",
        ) from exc


def _verify_artifact_file(artifact: TemporalPolicySourceArtifact) -> None:
    try:
        resolved = artifact.path.resolve(strict=True)
        info = resolved.stat()
    except (FileNotFoundError, OSError) as exc:
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_ARTIFACT_MISSING",
            "the Temporal policy artifact is unavailable",
        ) from exc
    if (
        artifact.path.is_symlink()
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_ARTIFACT_UNSAFE",
            "the Temporal policy artifact is not an owner-only regular file",
        )
    size, digest = _sha256_file(resolved)
    if size != artifact.size_bytes or digest != artifact.sha256:
        raise TemporalBackupError(
            "BACKUP_TEMPORAL_ARTIFACT_HASH_MISMATCH",
            "the Temporal policy artifact differs from its receipt",
        )
