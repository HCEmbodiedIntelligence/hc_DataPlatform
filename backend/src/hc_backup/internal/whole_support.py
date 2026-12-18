"""Receipt loaders, domain verification builders, and private file helpers."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from hc_backup.contracts import (
    ArtifactV1,
    StateDomainEvidenceV1,
    StateDomainsV1,
    canonical_json_bytes,
)

from .dependency_contracts import ConfigurationBackupArtifact
from .io_helpers import sha256_file
from .objects_contracts import AgeDecryptedReader, AgeEncryptedWriter, ObjectBackupArtifact
from .postgresql_contracts import LogicalDumpArtifact
from .temporal_contracts import TemporalPolicyArtifact
from .whole_contracts import (
    _MAX_PLAN_BYTES,
    _MAX_RECEIPT_BYTES,
    PreparedPostgreSQLArtifact,
    VerificationDomain,
    WholeBackupError,
    WholeBackupPlanV1,
    WholeVerificationEvidence,
)


def load_whole_backup_plan(path: Path) -> WholeBackupPlanV1:
    return _load_private_model(
        path,
        WholeBackupPlanV1,
        maximum_bytes=_MAX_PLAN_BYTES,
        error_code="BACKUP_WHOLE_PLAN_INVALID",
    )


def load_domain_receipt(path: Path, model: type[BaseModel]) -> BaseModel:
    return _load_private_model(
        path,
        model,
        maximum_bytes=_MAX_RECEIPT_BYTES,
        error_code="BACKUP_WHOLE_RECEIPT_INVALID",
    )


def prepare_postgresql_artifact(
    plan: WholeBackupPlanV1,
    artifact: LogicalDumpArtifact,
    *,
    staging_directory: Path,
    encryptor: AgeEncryptedWriter | None = None,
    decryptor: AgeDecryptedReader | None = None,
) -> PreparedPostgreSQLArtifact:
    staging = _secure_directory(staging_directory)
    _verify_local_artifact(
        artifact.path,
        size_bytes=artifact.size_bytes,
        sha256=artifact.sha256,
        staging=staging,
    )
    receipt_path = staging / "prepared-postgresql-receipt.json"
    if receipt_path.exists() or receipt_path.is_symlink():
        prepared = _load_private_model(
            receipt_path,
            PreparedPostgreSQLArtifact,
            maximum_bytes=_MAX_RECEIPT_BYTES,
            error_code="BACKUP_WHOLE_POSTGRESQL_PREPARE_INVALID",
        )
        if prepared.mode != plan.mode or prepared.source_sha256 != artifact.sha256:
            raise WholeBackupError(
                "BACKUP_WHOLE_POSTGRESQL_PREPARE_MISMATCH",
                "the prepared PostgreSQL receipt belongs to different source bytes",
            )
        _verify_local_artifact(
            prepared.path,
            size_bytes=prepared.size_bytes,
            sha256=prepared.sha256,
            staging=staging,
        )
        return prepared

    if plan.mode == "snapshot":
        prepared = PreparedPostgreSQLArtifact(
            mode="snapshot",
            source_sha256=artifact.sha256,
            path=artifact.path,
            logical_path="db/platform.dump",
            media_type="application/vnd.postgresql.custom",
            client_side_encryption="repository_kms_only",
            size_bytes=artifact.size_bytes,
            sha256=artifact.sha256,
        )
    else:
        if encryptor is None or decryptor is None:
            raise WholeBackupError(
                "BACKUP_WHOLE_AGE_REQUIRED",
                "portable PostgreSQL preparation requires external age encrypt/decrypt adapters",
            )
        destination = staging / "platform.dump.age"
        try:
            if destination.exists() or destination.is_symlink():
                _verify_local_artifact(
                    destination,
                    size_bytes=destination.stat().st_size,
                    sha256=_file_sha256(destination),
                    staging=staging,
                )
            else:
                with (
                    artifact.path.open("rb") as source,
                    encryptor.open(destination, cwd=staging) as encrypted,
                ):
                    while chunk := source.read(1024 * 1024):
                        encrypted.write(chunk)
            _verify_age_round_trip(
                destination,
                decryptor=decryptor,
                staging=staging,
                expected_size=artifact.size_bytes,
                expected_sha256=artifact.sha256,
            )
            prepared = PreparedPostgreSQLArtifact(
                mode="portable",
                source_sha256=artifact.sha256,
                path=destination,
                logical_path="db/platform.dump.age",
                media_type="application/vnd.postgresql.custom+age",
                client_side_encryption="age_x25519_v1",
                size_bytes=destination.stat().st_size,
                sha256=_file_sha256(destination),
            )
        except BaseException:
            with suppress(FileNotFoundError):
                destination.unlink()
            raise
    _write_private_model(receipt_path, prepared)
    return prepared


def verification_evidence(
    domain: VerificationDomain,
    *,
    receipt_path: Path,
    verification_summary: Mapping[str, object],
    verifier_identity: str,
    verified_at: datetime,
) -> WholeVerificationEvidence:
    receipt = _read_private_bytes(receipt_path, maximum_bytes=_MAX_RECEIPT_BYTES)
    return WholeVerificationEvidence(
        domain=domain,
        receipt_sha256=hashlib.sha256(receipt).hexdigest(),
        verification_sha256=hashlib.sha256(
            canonical_json_bytes(dict(verification_summary))
        ).hexdigest(),
        verifier_identity=verifier_identity,
        verified_at=verified_at,
    )


def policy_verification_evidence(
    domain: VerificationDomain,
    *,
    policy: Mapping[str, object],
    evidence_sha256: str,
    verifier_identity: str,
    verified_at: datetime,
) -> WholeVerificationEvidence:
    policy_bytes = canonical_json_bytes(dict(policy))
    return WholeVerificationEvidence(
        domain=domain,
        receipt_sha256=hashlib.sha256(policy_bytes).hexdigest(),
        verification_sha256=evidence_sha256,
        verifier_identity=verifier_identity,
        verified_at=verified_at,
    )


def _domain_artifacts(
    postgresql: PreparedPostgreSQLArtifact,
    objects: ObjectBackupArtifact,
    configuration: ConfigurationBackupArtifact,
    temporal: TemporalPolicyArtifact,
) -> tuple[ArtifactV1, ...]:
    result = [
        ArtifactV1(
            path=postgresql.logical_path,
            role="postgresql_dump",
            media_type=postgresql.media_type,
            size_bytes=postgresql.size_bytes,
            sha256=postgresql.sha256,
            client_side_encryption=postgresql.client_side_encryption,
        ),
        ArtifactV1(
            path=objects.inventory.logical_path,
            role="object_inventory",
            media_type=objects.inventory.media_type,
            size_bytes=objects.inventory.size_bytes,
            sha256=objects.inventory.sha256,
            client_side_encryption=objects.inventory.client_side_encryption,
        ),
        *(
            ArtifactV1(
                path=item.logical_path,
                role="object_part",
                media_type=item.media_type,
                size_bytes=item.size_bytes,
                sha256=item.sha256,
                client_side_encryption=item.client_side_encryption,
            )
            for item in objects.parts
        ),
        ArtifactV1(
            path=temporal.logical_path,
            role="temporal_policy",
            media_type=temporal.media_type,
            size_bytes=temporal.size_bytes,
            sha256=temporal.sha256,
            client_side_encryption=temporal.client_side_encryption,
        ),
        ArtifactV1(
            path=configuration.public_config.logical_path,
            role="public_config",
            media_type=configuration.public_config.media_type,
            size_bytes=configuration.public_config.size_bytes,
            sha256=configuration.public_config.sha256,
            client_side_encryption=configuration.public_config.client_side_encryption,
        ),
        ArtifactV1(
            path=configuration.secrets_envelope.logical_path,
            role="secrets_envelope",
            media_type=configuration.secrets_envelope.media_type,
            size_bytes=configuration.secrets_envelope.size_bytes,
            sha256=configuration.secrets_envelope.sha256,
            client_side_encryption=configuration.secrets_envelope.client_side_encryption,
        ),
    ]
    return tuple(sorted(result, key=lambda item: item.path))


def _state_domains(objects: ObjectBackupArtifact) -> StateDomainsV1:
    object_evidence = (objects.inventory.logical_path,) + tuple(
        item.logical_path for item in objects.parts
    )
    return StateDomainsV1(
        postgresql_business=StateDomainEvidenceV1(
            disposition="included",
            verification_status="verified",
            owner_role="database_operations",
            evidence_artifacts=("db/platform.dump",)
            if objects.inventory.mode == "snapshot"
            else ("db/platform.dump.age",),
        ),
        object_store=StateDomainEvidenceV1(
            disposition="included",
            verification_status="verified",
            owner_role="object_storage_operations",
            evidence_artifacts=object_evidence,
        ),
        temporal_workflows=StateDomainEvidenceV1(
            disposition="external",
            verification_status="external_verified",
            owner_role="temporal_operations",
            evidence_artifacts=("temporal/policy.json",),
        ),
        deployment_configuration=StateDomainEvidenceV1(
            disposition="included",
            verification_status="verified",
            owner_role="release_engineering",
            evidence_artifacts=("config/public.yaml",),
        ),
        secrets_and_kms=StateDomainEvidenceV1(
            disposition="external",
            verification_status="external_verified",
            owner_role="security_kms_operations",
            evidence_artifacts=(
                "secrets/envelope.json.age"
                if objects.inventory.mode == "portable"
                else "secrets/envelope.json",
            ),
        ),
        release_artifacts=StateDomainEvidenceV1(
            disposition="included",
            verification_status="verified",
            owner_role="release_engineering",
            evidence_artifacts=("checksums.sha256",),
        ),
        backup_repository=StateDomainEvidenceV1(
            disposition="included",
            verification_status="verified",
            owner_role="platform_sre",
            evidence_artifacts=("checksums.sha256",),
        ),
        runtime_logs=StateDomainEvidenceV1(
            disposition="external",
            verification_status="external_verified",
            owner_role="observability_operations",
            evidence_artifacts=("checksums.sha256",),
        ),
        external_dependencies=StateDomainEvidenceV1(
            disposition="external",
            verification_status="external_verified",
            owner_role="platform_sre",
            evidence_artifacts=("checksums.sha256",),
        ),
    )


def _validate_receipt_closure(
    plan: WholeBackupPlanV1,
    *,
    postgresql_receipt: LogicalDumpArtifact,
    postgresql_upload: PreparedPostgreSQLArtifact,
    object_receipt: ObjectBackupArtifact,
    configuration_receipt: ConfigurationBackupArtifact,
    temporal_receipt: TemporalPolicyArtifact,
    staging: Path,
) -> None:
    if (
        postgresql_upload.mode != plan.mode
        or postgresql_upload.source_sha256 != postgresql_receipt.sha256
        or object_receipt.inventory.mode != plan.mode
        or configuration_receipt.secrets_envelope.mode != plan.mode
        or temporal_receipt.mode != plan.mode
        or postgresql_receipt.source_evidence.migration_sha256
        != plan.release.migration_manifest_sha256
    ):
        raise WholeBackupError(
            "BACKUP_WHOLE_RECEIPT_MISMATCH",
            "a domain receipt differs from the immutable whole-backup plan",
        )
    for path, size, digest in (
        (
            postgresql_upload.path,
            postgresql_upload.size_bytes,
            postgresql_upload.sha256,
        ),
        (
            object_receipt.inventory.path,
            object_receipt.inventory.size_bytes,
            object_receipt.inventory.sha256,
        ),
        *((item.path, item.size_bytes, item.sha256) for item in object_receipt.parts),
        (
            configuration_receipt.public_config.path,
            configuration_receipt.public_config.size_bytes,
            configuration_receipt.public_config.sha256,
        ),
        (
            configuration_receipt.secrets_envelope.path,
            configuration_receipt.secrets_envelope.size_bytes,
            configuration_receipt.secrets_envelope.sha256,
        ),
        (temporal_receipt.path, temporal_receipt.size_bytes, temporal_receipt.sha256),
    ):
        _verify_local_artifact(path, size_bytes=size, sha256=digest, staging=staging)


def _path_for_artifact(
    logical_path: str,
    *,
    postgresql_upload: PreparedPostgreSQLArtifact,
    object_receipt: ObjectBackupArtifact,
    configuration_receipt: ConfigurationBackupArtifact,
    temporal_receipt: TemporalPolicyArtifact,
    checksums_path: Path,
) -> Path:
    mapping = {
        postgresql_upload.logical_path: postgresql_upload.path,
        object_receipt.inventory.logical_path: object_receipt.inventory.path,
        temporal_receipt.logical_path: temporal_receipt.path,
        configuration_receipt.public_config.logical_path: configuration_receipt.public_config.path,
        configuration_receipt.secrets_envelope.logical_path: (
            configuration_receipt.secrets_envelope.path
        ),
        "checksums.sha256": checksums_path,
        **{item.logical_path: item.path for item in object_receipt.parts},
    }
    try:
        return mapping[logical_path]
    except KeyError as exc:
        raise WholeBackupError(
            "BACKUP_WHOLE_ARTIFACT_MISSING", "a manifest artifact has no local source"
        ) from exc


def _verify_age_round_trip(
    path: Path,
    *,
    decryptor: AgeDecryptedReader,
    staging: Path,
    expected_size: int,
    expected_sha256: str,
) -> None:
    digest = hashlib.sha256()
    size = 0
    with decryptor.open(path, cwd=staging) as stream:
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            if size > expected_size:
                raise WholeBackupError(
                    "BACKUP_WHOLE_POSTGRESQL_ENCRYPTION_MISMATCH",
                    "the decrypted PostgreSQL artifact exceeded its source size",
                )
            digest.update(chunk)
    if size != expected_size or digest.hexdigest() != expected_sha256:
        raise WholeBackupError(
            "BACKUP_WHOLE_POSTGRESQL_ENCRYPTION_MISMATCH",
            "the encrypted PostgreSQL artifact does not round-trip to its source",
        )


ModelT = TypeVar("ModelT", bound=BaseModel)


def _load_private_model(
    path: Path,
    model: type[ModelT],
    *,
    maximum_bytes: int,
    error_code: str,
) -> ModelT:
    try:
        payload = _read_private_bytes(path, maximum_bytes=maximum_bytes)
        value = json.loads(payload, object_pairs_hook=_unique_json_object)
        return model.model_validate(value)
    except WholeBackupError:
        raise
    except (ValueError, ValidationError, json.JSONDecodeError) as exc:
        raise WholeBackupError(error_code, "a private backup document is invalid") from exc


def _read_private_bytes(path: Path, *, maximum_bytes: int) -> bytes:
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except (FileNotFoundError, OSError) as exc:
        raise WholeBackupError(
            "BACKUP_WHOLE_PRIVATE_FILE_INVALID", "a required private backup file is unavailable"
        ) from exc
    if (
        path.is_symlink()
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
        or info.st_size <= 0
        or info.st_size > maximum_bytes
    ):
        raise WholeBackupError(
            "BACKUP_WHOLE_PRIVATE_FILE_INVALID",
            "a required private backup file violates owner-only bounded policy",
        )
    return resolved.read_bytes()


def _secure_directory(path: Path) -> Path:
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except (FileNotFoundError, OSError) as exc:
        raise WholeBackupError(
            "BACKUP_WHOLE_STAGING_UNSAFE", "the whole-backup staging directory is unavailable"
        ) from exc
    if (
        path.is_symlink()
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise WholeBackupError(
            "BACKUP_WHOLE_STAGING_UNSAFE", "the whole-backup staging directory is not owner-only"
        )
    return resolved


def _verify_local_artifact(
    path: Path,
    *,
    size_bytes: int,
    sha256: str,
    staging: Path,
) -> None:
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
        resolved.relative_to(staging)
    except (FileNotFoundError, OSError, ValueError) as exc:
        raise WholeBackupError(
            "BACKUP_WHOLE_ARTIFACT_INVALID", "a domain artifact is outside private staging"
        ) from exc
    if (
        path.is_symlink()
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
        or info.st_size != size_bytes
        or _file_sha256(resolved) != sha256
    ):
        raise WholeBackupError(
            "BACKUP_WHOLE_ARTIFACT_MISMATCH",
            "a domain artifact differs from its verified receipt",
        )


def _write_private_model(path: Path, model: BaseModel) -> None:
    _write_or_compare_private_bytes(path, canonical_json_bytes(model.model_dump(mode="json")))


def _write_or_compare_private_model(path: Path, model: BaseModel) -> None:
    _write_or_compare_private_bytes(path, canonical_json_bytes(model.model_dump(mode="json")))


def _write_or_compare_private_bytes(path: Path, payload: bytes) -> None:
    if path.exists() or path.is_symlink():
        existing = _read_private_bytes(path, maximum_bytes=max(len(payload), 1))
        if existing != payload:
            raise WholeBackupError(
                "BACKUP_WHOLE_OPERATION_CONFLICT",
                "an immutable whole-backup artifact already contains different bytes",
            )
        return
    temporary = path.parent / f".{path.name}.{os.getpid()}.partial"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb", buffering=0) as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        directory_descriptor = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    except BaseException:
        with suppress(FileNotFoundError):
            temporary.unlink()
        raise


def _file_sha256(path: Path) -> str:
    return sha256_file(path, chunk_bytes=1024 * 1024)[1]


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result
