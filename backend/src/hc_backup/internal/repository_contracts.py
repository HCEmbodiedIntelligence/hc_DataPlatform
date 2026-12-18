"""Repository error contracts, S3/manifest ports, and manifest repository."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from hc_backup.contracts import (
    MAX_MANIFEST_BYTES,
    MAX_SIGNATURE_ENVELOPE_BYTES,
    ArtifactPath,
    KmsKeyReference,
    Sha256,
    VerifiedManifestV1,
)

_IDENTIFIER = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_PREFIX = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,255}$")
_MEDIA_TYPE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_-]*/[A-Za-z0-9][A-Za-z0-9.+_-]{0,126}$")
_MAX_CHECKPOINT_BYTES = 16 * 1024 * 1024


class BackupRepositoryError(ValueError):
    """Stable repository error that never exposes bucket, key, or vendor detail."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class RepositorySignedManifestArtifacts(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    repository_id: str = Field(pattern=_IDENTIFIER.pattern)
    backup_id: str = Field(pattern=_IDENTIFIER.pattern)
    manifest_bytes: bytes = Field(max_length=MAX_MANIFEST_BYTES)
    signature_bytes: bytes = Field(max_length=MAX_SIGNATURE_ENVELOPE_BYTES)
    manifest_version_id: str = Field(min_length=1, max_length=1024)
    signature_version_id: str = Field(min_length=1, max_length=1024)


class BackupManifestRepository(Protocol):
    @property
    def repository_id(self) -> str: ...

    def list_signed_manifests(self) -> tuple[RepositorySignedManifestArtifacts, ...]: ...


class S3Client(Protocol):
    def get_bucket_versioning(self, **kwargs: object) -> Mapping[str, Any]: ...

    def list_objects_v2(self, **kwargs: object) -> Mapping[str, Any]: ...

    def get_object(self, **kwargs: object) -> Mapping[str, Any]: ...


class S3BackupManifestRepository:
    """Reads versioned, compliance-locked signed manifests from independent S3."""

    def __init__(
        self,
        client: S3Client,
        *,
        bucket: str,
        repository_id: str,
        prefix: str = "whole-platform-backups",
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not _IDENTIFIER.fullmatch(repository_id):
            raise ValueError("repository_id is invalid")
        normalized_prefix = prefix.strip("/")
        if not _PREFIX.fullmatch(normalized_prefix) or any(
            part in {"", ".", ".."} for part in normalized_prefix.split("/")
        ):
            raise ValueError("backup repository prefix is invalid")
        if not bucket or len(bucket) > 255:
            raise ValueError("backup repository bucket is invalid")
        self._client = client
        self._bucket = bucket
        self._repository_id = repository_id
        self._prefix = normalized_prefix
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @property
    def repository_id(self) -> str:
        return self._repository_id

    def list_signed_manifests(self) -> tuple[RepositorySignedManifestArtifacts, ...]:
        self._assert_versioning_enabled()
        pairs = self._discover_artifact_pairs()
        return tuple(self._read_pair(backup_id) for backup_id in sorted(pairs))

    def _assert_versioning_enabled(self) -> None:
        try:
            response = self._client.get_bucket_versioning(Bucket=self._bucket)
        except Exception as exc:
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_READ_FAILED",
                "the backup repository versioning state could not be read",
            ) from exc
        if response.get("Status") != "Enabled":
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_VERSIONING_REQUIRED",
                "the backup repository must have versioning enabled",
            )

    def _discover_artifact_pairs(self) -> set[str]:
        continuation_token: str | None = None
        manifests: set[str] = set()
        signatures: set[str] = set()
        expected_prefix = f"{self._prefix}/"
        while True:
            request: dict[str, object] = {
                "Bucket": self._bucket,
                "Prefix": expected_prefix,
                "MaxKeys": 1000,
            }
            if continuation_token is not None:
                request["ContinuationToken"] = continuation_token
            try:
                response = self._client.list_objects_v2(**request)
            except Exception as exc:
                raise BackupRepositoryError(
                    "BACKUP_REPOSITORY_READ_FAILED",
                    "the signed manifest inventory could not be listed",
                ) from exc
            for item in response.get("Contents", []):
                if not isinstance(item, Mapping):
                    raise BackupRepositoryError(
                        "BACKUP_REPOSITORY_RESPONSE_INVALID",
                        "the signed manifest inventory response is malformed",
                    )
                key = item.get("Key")
                if not isinstance(key, str):
                    raise BackupRepositoryError(
                        "BACKUP_REPOSITORY_RESPONSE_INVALID",
                        "the signed manifest inventory response is malformed",
                    )
                relative = key.removeprefix(expected_prefix)
                parts = relative.split("/")
                if len(parts) != 2 or not _IDENTIFIER.fullmatch(parts[0]):
                    continue
                if parts[1] == "manifest.json":
                    manifests.add(parts[0])
                elif parts[1] == "signature.sig":
                    signatures.add(parts[0])
            if not bool(response.get("IsTruncated")):
                break
            next_token = response.get("NextContinuationToken")
            if not isinstance(next_token, str) or not next_token:
                raise BackupRepositoryError(
                    "BACKUP_REPOSITORY_RESPONSE_INVALID",
                    "the signed manifest inventory cursor is malformed",
                )
            continuation_token = next_token

        if manifests != signatures:
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_ARTIFACT_PAIR_INCOMPLETE",
                "every catalog manifest must have one detached signature envelope",
            )
        return manifests

    def _read_pair(self, backup_id: str) -> RepositorySignedManifestArtifacts:
        manifest_bytes, manifest_version_id = self._read_locked_object(
            f"{self._prefix}/{backup_id}/manifest.json",
            maximum_bytes=MAX_MANIFEST_BYTES,
        )
        signature_bytes, signature_version_id = self._read_locked_object(
            f"{self._prefix}/{backup_id}/signature.sig",
            maximum_bytes=MAX_SIGNATURE_ENVELOPE_BYTES,
        )
        return RepositorySignedManifestArtifacts(
            repository_id=self._repository_id,
            backup_id=backup_id,
            manifest_bytes=manifest_bytes,
            signature_bytes=signature_bytes,
            manifest_version_id=manifest_version_id,
            signature_version_id=signature_version_id,
        )

    def _read_locked_object(self, key: str, *, maximum_bytes: int) -> tuple[bytes, str]:
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=key)
            size = response.get("ContentLength")
            version_id = response.get("VersionId")
            lock_mode = response.get("ObjectLockMode")
            retain_until = response.get("ObjectLockRetainUntilDate")
            body = response.get("Body")
            if (
                not isinstance(size, int)
                or size < 0
                or size > maximum_bytes
                or not isinstance(version_id, str)
                or not version_id
                or version_id == "null"
                or lock_mode != "COMPLIANCE"
                or not isinstance(retain_until, datetime)
                or retain_until <= self._clock()
                or body is None
                or not callable(getattr(body, "read", None))
            ):
                close = getattr(body, "close", None)
                if callable(close):
                    close()
                raise BackupRepositoryError(
                    "BACKUP_REPOSITORY_OBJECT_POLICY_INVALID",
                    "a signed manifest artifact violates version, lock, or size policy",
                )
            try:
                payload = body.read(maximum_bytes + 1)
            finally:
                close = getattr(body, "close", None)
                if callable(close):
                    close()
        except BackupRepositoryError:
            raise
        except Exception as exc:
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_READ_FAILED",
                "a signed manifest artifact could not be read",
            ) from exc
        if not isinstance(payload, bytes) or len(payload) != size:
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_RESPONSE_INVALID",
                "a signed manifest artifact body did not match its bounded metadata",
            )
        return payload, version_id


class LockedRepositoryConfig(BaseModel):
    """Logical manifest policy plus adapter-private S3/KMS mapping."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repository_id: str = Field(pattern=_IDENTIFIER.pattern)
    provider: str = Field(pattern=r"^(s3_compatible|aws_s3|aliyun_oss)$")
    bucket: str = Field(min_length=1, max_length=255)
    bucket_reference: str = Field(min_length=1, max_length=255)
    prefix: str = Field(default="whole-platform-backups", pattern=_PREFIX.pattern)
    kms_key_reference: KmsKeyReference
    provider_kms_key_id: SecretStr
    provider_kms_observed_key_id: SecretStr
    provider_replica_destination: SecretStr
    retention_until: datetime
    cross_site_replica_reference: str = Field(min_length=1, max_length=255)
    multipart_threshold_bytes: int = Field(default=64 * 1024 * 1024, ge=5 * 1024 * 1024)
    multipart_part_bytes: int = Field(
        default=64 * 1024 * 1024,
        ge=5 * 1024 * 1024,
        le=5 * 1024 * 1024 * 1024,
    )
    send_small_object_checksum: bool = True

    @model_validator(mode="after")
    def require_safe_policy(self) -> LockedRepositoryConfig:
        normalized_prefix = self.prefix.strip("/")
        if normalized_prefix != self.prefix or any(
            part in {"", ".", ".."} for part in normalized_prefix.split("/")
        ):
            raise ValueError("backup repository prefix is not normalized")
        if self.retention_until.utcoffset() != timezone.utc.utcoffset(self.retention_until):
            raise ValueError("backup repository retention must be UTC")
        if self.retention_until.microsecond != 0:
            raise ValueError("backup repository retention must use whole-second precision")
        provider_key = self.provider_kms_key_id.get_secret_value()
        observed_provider_key = self.provider_kms_observed_key_id.get_secret_value()
        replica_destination = self.provider_replica_destination.get_secret_value()
        if (
            not provider_key
            or any(char in provider_key for char in "\x00\r\n")
            or not observed_provider_key
            or any(char in observed_provider_key for char in "\x00\r\n")
            or not replica_destination
            or any(char in replica_destination for char in "\x00\r\n")
        ):
            raise ValueError("provider KMS key identifier is invalid")
        return self


class RepositoryUploadSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    logical_path: ArtifactPath
    path: Path
    media_type: str = Field(min_length=1, max_length=127)
    size_bytes: int = Field(ge=0)
    sha256: Sha256

    @model_validator(mode="after")
    def require_media_type(self) -> RepositoryUploadSource:
        if _MEDIA_TYPE.fullmatch(self.media_type) is None:
            raise ValueError("repository upload media type is invalid")
        return self


class RepositoryStoredObject(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    logical_path: ArtifactPath
    version_id: str = Field(min_length=1, max_length=1024)
    size_bytes: int = Field(ge=0)
    sha256: Sha256
    resumed: bool


class RepositoryMultipartState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    logical_path: ArtifactPath
    upload_id: str = Field(min_length=1, max_length=2048)
    size_bytes: int = Field(ge=0)
    sha256: Sha256


class RepositoryUploadCheckpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    format_version: str = Field(pattern=r"^hc-backup-repository-upload-checkpoint/v1$")
    repository_id: str = Field(pattern=_IDENTIFIER.pattern)
    backup_id: str = Field(pattern=_IDENTIFIER.pattern)
    uploads: tuple[RepositoryMultipartState, ...] = ()

    @model_validator(mode="after")
    def require_unique_uploads(self) -> RepositoryUploadCheckpoint:
        paths = [item.logical_path for item in self.uploads]
        if paths != sorted(paths) or len(paths) != len(set(paths)):
            raise ValueError("repository multipart checkpoint paths must be sorted and unique")
        return self


@dataclass(frozen=True)
class RepositoryVerifiedManifest:
    verified_manifest: VerifiedManifestV1
    manifest_version_id: str
    signature_version_id: str


@dataclass(frozen=True)
class RepositoryVerifiedBackup:
    verified_manifest: VerifiedManifestV1
    artifact_paths: Mapping[str, Path]
    manifest_version_id: str
    signature_version_id: str


class BackupPayloadRepository(Protocol):
    """Signed immutable backup capabilities shared by publish and restore."""

    def preflight(self) -> None: ...

    def upload_file(
        self, backup_id: str, source: RepositoryUploadSource, *, checkpoint_path: Path
    ) -> RepositoryStoredObject: ...

    def verify_manifest(
        self, backup_id: str, *, public_keys_by_sha256: Mapping[str, Ed25519PublicKey]
    ) -> RepositoryVerifiedManifest: ...

    def verify_backup(
        self,
        backup_id: str,
        *,
        public_keys_by_sha256: Mapping[str, Ed25519PublicKey],
        staging_directory: Path,
    ) -> RepositoryVerifiedBackup: ...

    def restore_backup_payload(
        self,
        backup_id: str,
        *,
        public_keys_by_sha256: Mapping[str, Ed25519PublicKey],
        staging_directory: Path,
    ) -> RepositoryVerifiedBackup: ...


class S3WholeBackupClient(Protocol):
    def get_bucket_versioning(self, **kwargs: object) -> Mapping[str, Any]: ...

    def get_object_lock_configuration(self, **kwargs: object) -> Mapping[str, Any]: ...

    def get_bucket_replication(self, **kwargs: object) -> Mapping[str, Any]: ...

    def head_object(self, **kwargs: object) -> Mapping[str, Any]: ...

    def put_object(self, **kwargs: object) -> Mapping[str, Any]: ...

    def create_multipart_upload(self, **kwargs: object) -> Mapping[str, Any]: ...

    def list_parts(self, **kwargs: object) -> Mapping[str, Any]: ...

    def upload_part(self, **kwargs: object) -> Mapping[str, Any]: ...

    def complete_multipart_upload(self, **kwargs: object) -> Mapping[str, Any]: ...

    def abort_multipart_upload(self, **kwargs: object) -> Mapping[str, Any]: ...

    def get_object(self, **kwargs: object) -> Mapping[str, Any]: ...
