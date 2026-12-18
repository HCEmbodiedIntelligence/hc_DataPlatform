"""Filesystem backup repository and shared checkpoint/integrity helpers."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hc_backup.contracts import (
    MAX_MANIFEST_BYTES,
    MAX_SIGNATURE_ENVELOPE_BYTES,
    KmsKeyReference,
    canonical_json_bytes,
    parse_signature_envelope,
    verify_signed_manifest,
)

from .repository_contracts import (
    _IDENTIFIER,
    _MAX_CHECKPOINT_BYTES,
    BackupRepositoryError,
    RepositoryStoredObject,
    RepositoryUploadCheckpoint,
    RepositoryUploadSource,
    RepositoryVerifiedBackup,
    RepositoryVerifiedManifest,
)


class FunctionalFileRepositoryConfig(BaseModel):
    """Owner-only repository used solely by a disposable Compose exercise."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repository_id: str = Field(pattern=_IDENTIFIER.pattern)
    provider: str = Field(pattern=_IDENTIFIER.pattern)
    bucket_reference: str = Field(min_length=1, max_length=255)
    kms_key_reference: KmsKeyReference
    retention_until: datetime
    cross_site_replica_reference: str = Field(min_length=1, max_length=255)
    root_directory: Path
    run_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{5,63}$")

    @model_validator(mode="after")
    def require_disposable_root(self) -> FunctionalFileRepositoryConfig:
        if f"hc-migration-{self.run_id}" not in self.root_directory.name:
            raise ValueError("functional repository directory is not bound to the run ID")
        return self


class FunctionalFileBackupRepository:
    """Fail-closed local repository for the non-production Compose drill.

    Production continues to use :class:`S3LockedBackupRepository`. This adapter
    deliberately requires an owner-only, run-ID-named directory and never
    claims object lock, KMS, replication, or production durability.
    """

    def __init__(self, config: FunctionalFileRepositoryConfig) -> None:
        self.config = config

    def preflight(self) -> None:
        root = _secure_directory(self.config.root_directory)
        if root.name != self.config.root_directory.name:
            raise BackupRepositoryError(
                "BACKUP_FUNCTIONAL_REPOSITORY_UNSAFE",
                "the functional repository resolves outside its exact run directory",
            )
        if self.config.retention_until <= datetime.now(timezone.utc):
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_RETENTION_INVALID",
                "the backup repository retention is not in the future",
            )

    def upload_file(
        self,
        backup_id: str,
        source: RepositoryUploadSource,
        *,
        checkpoint_path: Path | None = None,
    ) -> RepositoryStoredObject:
        del checkpoint_path
        self._validate_identity(backup_id)
        self.preflight()
        resolved = _verify_upload_source(source)
        destination = self._path(backup_id, source.logical_path, create_parent=True)
        if destination.exists() or destination.is_symlink():
            _verify_restored_payload_file(
                destination,
                expected_size=source.size_bytes,
                expected_sha256=source.sha256,
            )
            return self._stored(source, resumed=True)
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with (
                resolved.open("rb") as input_stream,
                os.fdopen(descriptor, "wb", buffering=0) as output_stream,
            ):
                while chunk := input_stream.read(1024 * 1024):
                    output_stream.write(chunk)
                output_stream.flush()
                os.fsync(output_stream.fileno())
            _verify_restored_payload_file(
                destination,
                expected_size=source.size_bytes,
                expected_sha256=source.sha256,
            )
        except BaseException:
            with suppress(FileNotFoundError):
                destination.unlink()
            raise
        return self._stored(source, resumed=False)

    def verify_manifest(
        self,
        backup_id: str,
        *,
        public_keys_by_sha256: Mapping[str, Ed25519PublicKey],
    ) -> RepositoryVerifiedManifest:
        self._validate_identity(backup_id)
        self.preflight()
        manifest_bytes = self._read_bounded(backup_id, "manifest.json", MAX_MANIFEST_BYTES)
        signature_bytes = self._read_bounded(
            backup_id, "signature.sig", MAX_SIGNATURE_ENVELOPE_BYTES
        )
        envelope = parse_signature_envelope(signature_bytes)
        public_key = public_keys_by_sha256.get(envelope.public_key_sha256)
        if public_key is None:
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_SIGNER_UNTRUSTED",
                "the repository manifest signer is not pinned",
            )
        verified = verify_signed_manifest(manifest_bytes, signature_bytes, public_key=public_key)
        repository = verified.manifest.backup_repository
        if (
            verified.manifest.backup_id != backup_id
            or repository.repository_id != self.config.repository_id
            or repository.provider != self.config.provider
            or repository.bucket_reference != self.config.bucket_reference
            or repository.kms_key_reference != self.config.kms_key_reference
            or repository.retention_until != self.config.retention_until
            or repository.cross_site_replica_reference != self.config.cross_site_replica_reference
        ):
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_POLICY_MISMATCH",
                "the signed manifest does not bind the configured repository policy",
            )
        return RepositoryVerifiedManifest(
            verified_manifest=verified,
            manifest_version_id=self._version(manifest_bytes),
            signature_version_id=self._version(signature_bytes),
        )

    def verify_backup(
        self,
        backup_id: str,
        *,
        public_keys_by_sha256: Mapping[str, Ed25519PublicKey],
        staging_directory: Path,
    ) -> RepositoryVerifiedBackup:
        return self._verify_backup_payload(
            backup_id,
            public_keys_by_sha256=public_keys_by_sha256,
            staging_directory=staging_directory,
            resume=False,
        )

    def restore_backup_payload(
        self,
        backup_id: str,
        *,
        public_keys_by_sha256: Mapping[str, Ed25519PublicKey],
        staging_directory: Path,
    ) -> RepositoryVerifiedBackup:
        return self._verify_backup_payload(
            backup_id,
            public_keys_by_sha256=public_keys_by_sha256,
            staging_directory=staging_directory,
            resume=True,
        )

    def download_file(
        self,
        backup_id: str,
        logical_path: str,
        *,
        destination: Path,
        expected_size: int,
        expected_sha256: str,
    ) -> str:
        source = self._path(backup_id, logical_path, create_parent=False)
        _verify_restored_payload_file(
            source,
            expected_size=expected_size,
            expected_sha256=expected_sha256,
        )
        if destination.exists() or destination.is_symlink():
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_DOWNLOAD_EXISTS",
                "a repository download destination already exists",
            )
        _private_parent_directories(destination)
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with (
                source.open("rb") as input_stream,
                os.fdopen(descriptor, "wb", buffering=0) as output_stream,
            ):
                while chunk := input_stream.read(1024 * 1024):
                    output_stream.write(chunk)
                output_stream.flush()
                os.fsync(output_stream.fileno())
            _verify_restored_payload_file(
                destination,
                expected_size=expected_size,
                expected_sha256=expected_sha256,
            )
        except BaseException:
            with suppress(FileNotFoundError):
                destination.unlink()
            raise
        return self._version(source.read_bytes())

    def _verify_backup_payload(
        self,
        backup_id: str,
        *,
        public_keys_by_sha256: Mapping[str, Ed25519PublicKey],
        staging_directory: Path,
        resume: bool,
    ) -> RepositoryVerifiedBackup:
        authenticated = self.verify_manifest(backup_id, public_keys_by_sha256=public_keys_by_sha256)
        staging = _secure_directory(staging_directory)
        artifact_paths: dict[str, Path] = {}
        for artifact in authenticated.verified_manifest.manifest.artifacts:
            destination = _artifact_destination(staging, artifact.path)
            if resume and (destination.exists() or destination.is_symlink()):
                _verify_restored_payload_file(
                    destination,
                    expected_size=artifact.size_bytes,
                    expected_sha256=artifact.sha256,
                )
            else:
                self.download_file(
                    backup_id,
                    artifact.path,
                    destination=destination,
                    expected_size=artifact.size_bytes,
                    expected_sha256=artifact.sha256,
                )
            artifact_paths[artifact.path] = destination
        return RepositoryVerifiedBackup(
            verified_manifest=authenticated.verified_manifest,
            artifact_paths=artifact_paths,
            manifest_version_id=authenticated.manifest_version_id,
            signature_version_id=authenticated.signature_version_id,
        )

    def _read_bounded(self, backup_id: str, logical_path: str, maximum: int) -> bytes:
        path = self._path(backup_id, logical_path, create_parent=False)
        try:
            info = path.stat()
            if (
                path.is_symlink()
                or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077
                or not 0 < info.st_size <= maximum
            ):
                raise ValueError("file policy differs")
            payload = path.read_bytes()
        except Exception as exc:
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_READ_FAILED",
                "a signed repository artifact could not be read",
            ) from exc
        return payload

    def _path(self, backup_id: str, logical_path: str, *, create_parent: bool) -> Path:
        self._validate_identity(backup_id)
        if any(part in {"", ".", ".."} for part in logical_path.split("/")):
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_PATH_INVALID", "a repository artifact path is invalid"
            )
        root = _secure_directory(self.config.root_directory)
        backup = root / backup_id
        if create_parent:
            backup.mkdir(mode=0o700, exist_ok=True)
            _private_parent_directories(backup / "placeholder")
        elif not backup.is_dir():
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_READ_FAILED", "the requested backup is unavailable"
            )
        destination = backup.joinpath(*logical_path.split("/"))
        if create_parent:
            _private_parent_directories(destination)
        if destination.resolve(strict=False).parent != destination.parent.resolve(strict=False):
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_PATH_INVALID", "a repository artifact path escapes its backup"
            )
        return destination

    @staticmethod
    def _version(payload: bytes) -> str:
        return "functional-sha256-" + hashlib.sha256(payload).hexdigest()

    @classmethod
    def _stored(cls, source: RepositoryUploadSource, *, resumed: bool) -> RepositoryStoredObject:
        return RepositoryStoredObject(
            logical_path=source.logical_path,
            version_id="functional-sha256-" + source.sha256,
            size_bytes=source.size_bytes,
            sha256=source.sha256,
            resumed=resumed,
        )

    @staticmethod
    def _validate_identity(backup_id: str) -> None:
        if _IDENTIFIER.fullmatch(backup_id) is None:
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_IDENTITY_INVALID", "the backup identity is invalid"
            )


def _verify_upload_source(source: RepositoryUploadSource) -> Path:
    try:
        resolved = source.path.resolve(strict=True)
        info = resolved.stat()
    except (FileNotFoundError, OSError) as exc:
        raise BackupRepositoryError(
            "BACKUP_REPOSITORY_SOURCE_INVALID", "a repository upload source is unavailable"
        ) from exc
    if (
        source.path.is_symlink()
        or not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) & 0o077
        or info.st_size != source.size_bytes
    ):
        raise BackupRepositoryError(
            "BACKUP_REPOSITORY_SOURCE_INVALID",
            "a repository upload source violates owner-only file policy",
        )
    digest = hashlib.sha256()
    with resolved.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    if digest.hexdigest() != source.sha256:
        raise BackupRepositoryError(
            "BACKUP_REPOSITORY_SOURCE_MISMATCH",
            "a repository upload source differs from its receipt hash",
        )
    return resolved


def _normalized_metadata(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {str(key).lower(): str(item) for key, item in value.items()}


def _is_not_found(error: BaseException) -> bool:
    response = getattr(error, "response", None)
    if not isinstance(response, Mapping):
        return isinstance(error, (FileNotFoundError, KeyError))
    details = response.get("Error")
    if not isinstance(details, Mapping):
        return False
    return str(details.get("Code")) in {"404", "NoSuchKey", "NotFound"}


def _secure_directory(path: Path) -> Path:
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except (FileNotFoundError, OSError) as exc:
        raise BackupRepositoryError(
            "BACKUP_REPOSITORY_STAGING_UNSAFE",
            "the repository verification staging directory is unavailable",
        ) from exc
    if (
        path.is_symlink()
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise BackupRepositoryError(
            "BACKUP_REPOSITORY_STAGING_UNSAFE",
            "the repository verification staging directory is not owner-only",
        )
    return resolved


def _verify_restored_payload_file(
    path: Path,
    *,
    expected_size: int,
    expected_sha256: str,
) -> None:
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except (FileNotFoundError, OSError) as exc:
        raise BackupRepositoryError(
            "BACKUP_REPOSITORY_ARTIFACT_MISMATCH",
            "a resumed restore artifact is unavailable",
        ) from exc
    if (
        path.is_symlink()
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
        or info.st_size != expected_size
    ):
        raise BackupRepositoryError(
            "BACKUP_REPOSITORY_ARTIFACT_MISMATCH",
            "a resumed restore artifact has unsafe or changed metadata",
        )
    digest = hashlib.sha256()
    with resolved.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    if digest.hexdigest() != expected_sha256:
        raise BackupRepositoryError(
            "BACKUP_REPOSITORY_ARTIFACT_MISMATCH",
            "a resumed restore artifact differs from its signed hash",
        )


def _private_parent_directories(path: Path) -> None:
    missing: list[Path] = []
    current = path.parent
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)
    info = path.parent.stat()
    if (
        path.parent.is_symlink()
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise BackupRepositoryError(
            "BACKUP_REPOSITORY_STAGING_UNSAFE",
            "a repository artifact parent directory is not owner-only",
        )


def _artifact_destination(staging: Path, logical_path: str) -> Path:
    if any(part in {"", ".", ".."} for part in logical_path.split("/")):
        raise BackupRepositoryError(
            "BACKUP_REPOSITORY_PATH_INVALID", "a signed artifact path is invalid"
        )
    destination = staging.joinpath(*logical_path.split("/"))
    if destination.resolve(strict=False).parent != destination.parent.resolve(strict=False):
        raise BackupRepositoryError(
            "BACKUP_REPOSITORY_PATH_INVALID", "a signed artifact path escapes staging"
        )
    return destination


def _load_upload_checkpoint(
    path: Path,
    *,
    repository_id: str,
    backup_id: str,
) -> RepositoryUploadCheckpoint:
    if not path.exists():
        checkpoint = RepositoryUploadCheckpoint(
            format_version="hc-backup-repository-upload-checkpoint/v1",
            repository_id=repository_id,
            backup_id=backup_id,
        )
        _write_upload_checkpoint(path, checkpoint)
        return checkpoint
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
        if (
            path.is_symlink()
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_size > _MAX_CHECKPOINT_BYTES
        ):
            raise ValueError("checkpoint file policy differs")
        payload = resolved.read_bytes()
        value = json.loads(payload, object_pairs_hook=_unique_json_object)
        checkpoint = RepositoryUploadCheckpoint.model_validate(value)
    except BackupRepositoryError:
        raise
    except Exception as exc:
        raise BackupRepositoryError(
            "BACKUP_REPOSITORY_CHECKPOINT_INVALID",
            "the multipart upload checkpoint is invalid",
        ) from exc
    if checkpoint.repository_id != repository_id or checkpoint.backup_id != backup_id:
        raise BackupRepositoryError(
            "BACKUP_REPOSITORY_CHECKPOINT_MISMATCH",
            "the multipart upload checkpoint belongs to another backup",
        )
    return checkpoint


def _write_upload_checkpoint(path: Path, checkpoint: RepositoryUploadCheckpoint) -> None:
    _private_parent_directories(path)
    temporary = path.parent / f".{path.name}.{os.getpid()}.partial"
    with suppress(FileNotFoundError):
        temporary.unlink()
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb", buffering=0) as stream:
            stream.write(canonical_json_bytes(checkpoint.model_dump(mode="json")))
            stream.write(b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    except BaseException:
        with suppress(FileNotFoundError):
            temporary.unlink()
        raise


def _unique_json_object(pairs: Sequence[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_CHECKPOINT_INVALID",
                "the multipart upload checkpoint has duplicate members",
            )
        result[key] = value
    return result
