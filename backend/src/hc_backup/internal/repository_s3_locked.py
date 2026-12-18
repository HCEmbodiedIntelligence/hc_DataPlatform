"""Versioned object-lock S3 backup payload repository."""

from __future__ import annotations

import base64
import hashlib
import os
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from hc_backup.contracts import (
    MAX_MANIFEST_BYTES,
    MAX_SIGNATURE_ENVELOPE_BYTES,
    parse_signature_envelope,
    verify_signed_manifest,
)

from .repository_contracts import (
    _IDENTIFIER,
    BackupRepositoryError,
    LockedRepositoryConfig,
    RepositoryMultipartState,
    RepositoryStoredObject,
    RepositoryUploadSource,
    RepositoryVerifiedBackup,
    RepositoryVerifiedManifest,
    S3WholeBackupClient,
)
from .repository_files import (
    _artifact_destination,
    _is_not_found,
    _load_upload_checkpoint,
    _normalized_metadata,
    _private_parent_directories,
    _secure_directory,
    _verify_restored_payload_file,
    _verify_upload_source,
    _write_upload_checkpoint,
)


class S3LockedBackupRepository:
    """Idempotent whole-backup payload writer and independent strict reader."""

    def __init__(
        self,
        client: S3WholeBackupClient,
        config: LockedRepositoryConfig,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._client = client
        self.config = config
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def preflight(self) -> None:
        if self.config.retention_until <= self._clock():
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_RETENTION_INVALID",
                "the backup repository retention is not in the future",
            )
        try:
            versioning = self._client.get_bucket_versioning(Bucket=self.config.bucket)
            lock = self._client.get_object_lock_configuration(Bucket=self.config.bucket)
            replication = self._client.get_bucket_replication(Bucket=self.config.bucket)
        except Exception as exc:
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_PREFLIGHT_FAILED",
                "the backup repository policy could not be read",
            ) from exc
        lock_config = lock.get("ObjectLockConfiguration")
        if versioning.get("Status") != "Enabled":
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_VERSIONING_REQUIRED",
                "the backup repository must have versioning enabled",
            )
        if (
            not isinstance(lock_config, Mapping)
            or lock_config.get("ObjectLockEnabled") != "Enabled"
        ):
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_OBJECT_LOCK_REQUIRED",
                "the backup repository must have object lock enabled",
            )
        replication_config = replication.get("ReplicationConfiguration")
        rules = (
            replication_config.get("Rules", []) if isinstance(replication_config, Mapping) else []
        )
        expected_destination = self.config.provider_replica_destination.get_secret_value()
        if not any(
            isinstance(rule, Mapping)
            and rule.get("Status") == "Enabled"
            and isinstance(rule.get("Destination"), Mapping)
            and rule["Destination"].get("Bucket") == expected_destination
            for rule in rules
        ):
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_REPLICATION_REQUIRED",
                "the backup repository must have its exact cross-site replication enabled",
            )

    def upload_file(
        self,
        backup_id: str,
        source: RepositoryUploadSource,
        *,
        checkpoint_path: Path | None = None,
    ) -> RepositoryStoredObject:
        self._validate_identity(backup_id)
        self.preflight()
        resolved = _verify_upload_source(source)
        key = self._key(backup_id, source.logical_path)
        existing = self._head_optional(key)
        if existing is not None:
            version_id = self._validate_head(existing, source)
            return RepositoryStoredObject(
                logical_path=source.logical_path,
                version_id=version_id,
                size_bytes=source.size_bytes,
                sha256=source.sha256,
                resumed=True,
            )
        if source.size_bytes < self.config.multipart_threshold_bytes:
            version_id = self._put_small(key, source, resolved)
        else:
            if checkpoint_path is None:
                raise BackupRepositoryError(
                    "BACKUP_REPOSITORY_CHECKPOINT_REQUIRED",
                    "multipart repository upload requires an owner-only checkpoint",
                )
            version_id = self._put_multipart(
                backup_id,
                key,
                source,
                resolved,
                checkpoint_path=checkpoint_path,
            )
        return RepositoryStoredObject(
            logical_path=source.logical_path,
            version_id=version_id,
            size_bytes=source.size_bytes,
            sha256=source.sha256,
            resumed=False,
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
            resume_verified_files=False,
        )

    def restore_backup_payload(
        self,
        backup_id: str,
        *,
        public_keys_by_sha256: Mapping[str, Ed25519PublicKey],
        staging_directory: Path,
    ) -> RepositoryVerifiedBackup:
        """Download or re-verify an exact signed payload for resumable restore."""

        return self._verify_backup_payload(
            backup_id,
            public_keys_by_sha256=public_keys_by_sha256,
            staging_directory=staging_directory,
            resume_verified_files=True,
        )

    def _verify_backup_payload(
        self,
        backup_id: str,
        *,
        public_keys_by_sha256: Mapping[str, Ed25519PublicKey],
        staging_directory: Path,
        resume_verified_files: bool,
    ) -> RepositoryVerifiedBackup:
        authenticated = self.verify_manifest(
            backup_id,
            public_keys_by_sha256=public_keys_by_sha256,
        )
        staging = _secure_directory(staging_directory)
        verified = authenticated.verified_manifest
        manifest = verified.manifest
        artifact_paths: dict[str, Path] = {}
        for artifact in manifest.artifacts:
            destination = _artifact_destination(staging, artifact.path)
            if resume_verified_files and (destination.exists() or destination.is_symlink()):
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
            verified_manifest=verified,
            artifact_paths=artifact_paths,
            manifest_version_id=authenticated.manifest_version_id,
            signature_version_id=authenticated.signature_version_id,
        )

    def verify_manifest(
        self,
        backup_id: str,
        *,
        public_keys_by_sha256: Mapping[str, Ed25519PublicKey],
    ) -> RepositoryVerifiedManifest:
        """Authenticate repository metadata without downloading backup payloads."""

        self._validate_identity(backup_id)
        self.preflight()
        manifest_bytes, manifest_version = self._read_bounded_bytes(
            backup_id,
            "manifest.json",
            maximum_bytes=MAX_MANIFEST_BYTES,
        )
        signature_bytes, signature_version = self._read_bounded_bytes(
            backup_id,
            "signature.sig",
            maximum_bytes=MAX_SIGNATURE_ENVELOPE_BYTES,
        )
        envelope = parse_signature_envelope(signature_bytes)
        public_key = public_keys_by_sha256.get(envelope.public_key_sha256)
        if public_key is None:
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_SIGNER_UNTRUSTED",
                "the repository manifest signer is not pinned",
            )
        verified = verify_signed_manifest(
            manifest_bytes,
            signature_bytes,
            public_key=public_key,
        )
        manifest = verified.manifest
        if (
            manifest.backup_id != backup_id
            or manifest.backup_repository.repository_id != self.config.repository_id
            or manifest.backup_repository.provider != self.config.provider
            or manifest.backup_repository.bucket_reference != self.config.bucket_reference
            or manifest.backup_repository.kms_key_reference != self.config.kms_key_reference
            or manifest.backup_repository.retention_until != self.config.retention_until
            or manifest.backup_repository.cross_site_replica_reference
            != self.config.cross_site_replica_reference
        ):
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_POLICY_MISMATCH",
                "the signed manifest does not bind the configured repository policy",
            )
        return RepositoryVerifiedManifest(
            verified_manifest=verified,
            manifest_version_id=manifest_version,
            signature_version_id=signature_version,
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
        self._validate_identity(backup_id)
        key = self._key(backup_id, logical_path)
        if destination.exists() or destination.is_symlink():
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_DOWNLOAD_EXISTS",
                "a repository download destination already exists",
            )
        _private_parent_directories(destination)
        try:
            response = self._client.get_object(Bucket=self.config.bucket, Key=key)
            version_id = self._validate_read_metadata(
                response,
                expected_size=expected_size,
                expected_sha256=expected_sha256,
            )
            body = response.get("Body")
            if body is None or not callable(getattr(body, "read", None)):
                raise BackupRepositoryError(
                    "BACKUP_REPOSITORY_RESPONSE_INVALID",
                    "a repository object body is unavailable",
                )
            descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            digest = hashlib.sha256()
            written = 0
            try:
                with os.fdopen(descriptor, "wb", buffering=0) as stream:
                    while True:
                        chunk = body.read(1024 * 1024)
                        if not isinstance(chunk, bytes):
                            raise BackupRepositoryError(
                                "BACKUP_REPOSITORY_RESPONSE_INVALID",
                                "a repository object returned non-byte content",
                            )
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > expected_size:
                            raise BackupRepositoryError(
                                "BACKUP_REPOSITORY_ARTIFACT_MISMATCH",
                                "a repository artifact exceeded its signed size",
                            )
                        digest.update(chunk)
                        stream.write(chunk)
                    stream.flush()
                    os.fsync(stream.fileno())
            finally:
                close = getattr(body, "close", None)
                if callable(close):
                    close()
        except BackupRepositoryError:
            with suppress(FileNotFoundError):
                destination.unlink()
            raise
        except Exception as exc:
            with suppress(FileNotFoundError):
                destination.unlink()
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_READ_FAILED",
                "a repository artifact could not be read",
            ) from exc
        if written != expected_size or digest.hexdigest() != expected_sha256:
            with suppress(FileNotFoundError):
                destination.unlink()
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_ARTIFACT_MISMATCH",
                "a repository artifact differs from its signed size or hash",
            )
        return version_id

    def _read_bounded_bytes(
        self,
        backup_id: str,
        logical_path: str,
        *,
        maximum_bytes: int,
    ) -> tuple[bytes, str]:
        key = self._key(backup_id, logical_path)
        try:
            response = self._client.get_object(Bucket=self.config.bucket, Key=key)
            size = response.get("ContentLength")
            metadata = _normalized_metadata(response.get("Metadata"))
            expected_sha256 = metadata.get("hc-sha256")
            if (
                not isinstance(size, int)
                or size < 1
                or size > maximum_bytes
                or expected_sha256 is None
            ):
                raise BackupRepositoryError(
                    "BACKUP_REPOSITORY_OBJECT_POLICY_INVALID",
                    "a signed repository artifact violates its bounded policy",
                )
            version_id = self._validate_read_metadata(
                response,
                expected_size=size,
                expected_sha256=expected_sha256,
            )
            body = response.get("Body")
            if body is None or not callable(getattr(body, "read", None)):
                raise BackupRepositoryError(
                    "BACKUP_REPOSITORY_RESPONSE_INVALID",
                    "a signed repository artifact body is unavailable",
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
                "a signed repository artifact could not be read",
            ) from exc
        if (
            not isinstance(payload, bytes)
            or len(payload) != size
            or hashlib.sha256(payload).hexdigest() != expected_sha256
        ):
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_ARTIFACT_MISMATCH",
                "a signed repository artifact differs from its protected metadata",
            )
        return payload, version_id

    def _put_small(self, key: str, source: RepositoryUploadSource, resolved: Path) -> str:
        checksum = base64.b64encode(bytes.fromhex(source.sha256)).decode("ascii")
        request: dict[str, object] = {
            "Bucket": self.config.bucket,
            "Key": key,
            "ContentLength": source.size_bytes,
            "ContentType": source.media_type,
            "ServerSideEncryption": "aws:kms",
            "SSEKMSKeyId": self.config.provider_kms_key_id.get_secret_value(),
            "ObjectLockMode": "COMPLIANCE",
            "ObjectLockRetainUntilDate": self.config.retention_until,
            "Metadata": {"hc-sha256": source.sha256},
            "IfNoneMatch": "*",
        }
        if self.config.send_small_object_checksum:
            request["ChecksumSHA256"] = checksum
        try:
            with resolved.open("rb") as stream:
                self._client.put_object(Body=stream, **request)
        except Exception as exc:
            existing = self._head_optional(key)
            if existing is None:
                raise BackupRepositoryError(
                    "BACKUP_REPOSITORY_WRITE_FAILED",
                    "a repository artifact could not be created",
                ) from exc
            return self._validate_head(existing, source)
        head = self._head_required(key)
        return self._validate_head(head, source)

    def _put_multipart(
        self,
        backup_id: str,
        key: str,
        source: RepositoryUploadSource,
        resolved: Path,
        *,
        checkpoint_path: Path,
    ) -> str:
        checkpoint = _load_upload_checkpoint(
            checkpoint_path,
            repository_id=self.config.repository_id,
            backup_id=backup_id,
        )
        state = next(
            (item for item in checkpoint.uploads if item.logical_path == source.logical_path),
            None,
        )
        if state is not None and (state.size_bytes, state.sha256) != (
            source.size_bytes,
            source.sha256,
        ):
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_CHECKPOINT_MISMATCH",
                "a multipart checkpoint is bound to different artifact bytes",
            )
        if state is None:
            try:
                response = self._client.create_multipart_upload(
                    Bucket=self.config.bucket,
                    Key=key,
                    ContentType=source.media_type,
                    ChecksumAlgorithm="SHA256",
                    ServerSideEncryption="aws:kms",
                    SSEKMSKeyId=self.config.provider_kms_key_id.get_secret_value(),
                    ObjectLockMode="COMPLIANCE",
                    ObjectLockRetainUntilDate=self.config.retention_until,
                    Metadata={"hc-sha256": source.sha256},
                )
                upload_id = response.get("UploadId")
            except Exception as exc:
                raise BackupRepositoryError(
                    "BACKUP_REPOSITORY_WRITE_FAILED",
                    "a multipart repository upload could not be created",
                ) from exc
            if not isinstance(upload_id, str) or not upload_id:
                raise BackupRepositoryError(
                    "BACKUP_REPOSITORY_RESPONSE_INVALID",
                    "the repository returned an invalid multipart identity",
                )
            state = RepositoryMultipartState(
                logical_path=source.logical_path,
                upload_id=upload_id,
                size_bytes=source.size_bytes,
                sha256=source.sha256,
            )
            checkpoint = checkpoint.model_copy(
                update={
                    "uploads": tuple(
                        sorted((*checkpoint.uploads, state), key=lambda item: item.logical_path)
                    )
                }
            )
            _write_upload_checkpoint(checkpoint_path, checkpoint)
        uploaded = self._list_parts(key, state.upload_id)
        completed: list[dict[str, object]] = []
        with resolved.open("rb") as stream:
            part_number = 1
            while chunk := stream.read(self.config.multipart_part_bytes):
                checksum = base64.b64encode(hashlib.sha256(chunk).digest()).decode("ascii")
                existing = uploaded.get(part_number)
                if existing is not None:
                    if existing[1] != len(chunk) or existing[2] != checksum:
                        raise BackupRepositoryError(
                            "BACKUP_REPOSITORY_MULTIPART_MISMATCH",
                            "a resumed multipart part differs from the local artifact",
                        )
                    etag = existing[0]
                else:
                    try:
                        response = self._client.upload_part(
                            Bucket=self.config.bucket,
                            Key=key,
                            UploadId=state.upload_id,
                            PartNumber=part_number,
                            Body=chunk,
                            ContentLength=len(chunk),
                            ChecksumSHA256=checksum,
                        )
                    except Exception as exc:
                        raise BackupRepositoryError(
                            "BACKUP_REPOSITORY_WRITE_FAILED",
                            "a multipart repository part could not be uploaded",
                        ) from exc
                    etag_value = response.get("ETag")
                    returned_checksum = response.get("ChecksumSHA256")
                    if (
                        not isinstance(etag_value, str)
                        or not etag_value
                        or returned_checksum != checksum
                    ):
                        raise BackupRepositoryError(
                            "BACKUP_REPOSITORY_RESPONSE_INVALID",
                            "the repository returned invalid multipart part evidence",
                        )
                    etag = etag_value
                completed.append(
                    {"ETag": etag, "PartNumber": part_number, "ChecksumSHA256": checksum}
                )
                part_number += 1
        try:
            self._client.complete_multipart_upload(
                Bucket=self.config.bucket,
                Key=key,
                UploadId=state.upload_id,
                MultipartUpload={"Parts": completed},
            )
        except Exception as exc:
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_WRITE_FAILED",
                "the multipart repository upload could not be completed",
            ) from exc
        checkpoint = checkpoint.model_copy(
            update={
                "uploads": tuple(
                    item for item in checkpoint.uploads if item.logical_path != source.logical_path
                )
            }
        )
        _write_upload_checkpoint(checkpoint_path, checkpoint)
        return self._validate_head(self._head_required(key), source)

    def _list_parts(self, key: str, upload_id: str) -> dict[int, tuple[str, int, str]]:
        marker: int | None = None
        result: dict[int, tuple[str, int, str]] = {}
        while True:
            request: dict[str, object] = {
                "Bucket": self.config.bucket,
                "Key": key,
                "UploadId": upload_id,
                "MaxParts": 1000,
            }
            if marker is not None:
                request["PartNumberMarker"] = marker
            try:
                response = self._client.list_parts(**request)
            except Exception as exc:
                raise BackupRepositoryError(
                    "BACKUP_REPOSITORY_CHECKPOINT_UNAVAILABLE",
                    "a resumed multipart upload could not be inspected",
                ) from exc
            for item in response.get("Parts", []):
                if not isinstance(item, Mapping):
                    raise BackupRepositoryError(
                        "BACKUP_REPOSITORY_RESPONSE_INVALID",
                        "the multipart part inventory is malformed",
                    )
                number = item.get("PartNumber")
                etag = item.get("ETag")
                size = item.get("Size")
                checksum = item.get("ChecksumSHA256")
                if (
                    not isinstance(number, int)
                    or number <= 0
                    or number in result
                    or not isinstance(etag, str)
                    or not etag
                    or not isinstance(size, int)
                    or size <= 0
                    or not isinstance(checksum, str)
                    or not checksum
                ):
                    raise BackupRepositoryError(
                        "BACKUP_REPOSITORY_RESPONSE_INVALID",
                        "the multipart part inventory is malformed",
                    )
                result[number] = (etag, size, checksum)
            if not bool(response.get("IsTruncated")):
                break
            next_marker = response.get("NextPartNumberMarker")
            if not isinstance(next_marker, int) or next_marker <= 0:
                raise BackupRepositoryError(
                    "BACKUP_REPOSITORY_RESPONSE_INVALID",
                    "the multipart part inventory cursor is malformed",
                )
            marker = next_marker
        if sorted(result) != list(range(1, len(result) + 1)):
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_MULTIPART_MISMATCH",
                "the resumed multipart upload has a non-contiguous part set",
            )
        return result

    def _head_optional(self, key: str) -> Mapping[str, Any] | None:
        try:
            return self._client.head_object(Bucket=self.config.bucket, Key=key)
        except Exception as exc:
            if _is_not_found(exc):
                return None
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_READ_FAILED",
                "a repository artifact identity could not be inspected",
            ) from exc

    def _head_required(self, key: str) -> Mapping[str, Any]:
        response = self._head_optional(key)
        if response is None:
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_ARTIFACT_MISSING",
                "a repository artifact is missing after upload",
            )
        return response

    def _validate_head(
        self,
        response: Mapping[str, Any],
        source: RepositoryUploadSource,
    ) -> str:
        return self._validate_read_metadata(
            response,
            expected_size=source.size_bytes,
            expected_sha256=source.sha256,
        )

    def _validate_read_metadata(
        self,
        response: Mapping[str, Any],
        *,
        expected_size: int,
        expected_sha256: str,
    ) -> str:
        metadata = _normalized_metadata(response.get("Metadata"))
        version_id = response.get("VersionId")
        retain_until = response.get("ObjectLockRetainUntilDate")
        provider_key_id = response.get("SSEKMSKeyId")
        if (
            response.get("ContentLength") != expected_size
            or metadata.get("hc-sha256") != expected_sha256
            or not isinstance(version_id, str)
            or not version_id
            or version_id == "null"
            or response.get("ServerSideEncryption") != "aws:kms"
            or provider_key_id != self.config.provider_kms_observed_key_id.get_secret_value()
            or response.get("ObjectLockMode") != "COMPLIANCE"
            or not isinstance(retain_until, datetime)
            or retain_until < self.config.retention_until
        ):
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_OBJECT_POLICY_INVALID",
                "a repository artifact violates its signed encryption, lock, or hash policy",
            )
        return version_id

    def _key(self, backup_id: str, logical_path: str) -> str:
        if any(part in {"", ".", ".."} for part in logical_path.split("/")):
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_PATH_INVALID", "a repository artifact path is invalid"
            )
        return f"{self.config.prefix}/{backup_id}/{logical_path}"

    @staticmethod
    def _validate_identity(backup_id: str) -> None:
        if _IDENTIFIER.fullmatch(backup_id) is None:
            raise BackupRepositoryError(
                "BACKUP_REPOSITORY_IDENTITY_INVALID", "the backup identity is invalid"
            )
