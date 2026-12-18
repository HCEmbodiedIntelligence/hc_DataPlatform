"""Fenced S3 object restore adapter for snapshot and portable backups."""

from __future__ import annotations

import base64
import hashlib
import os
import stat
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO

from hc_backup.contracts import canonical_json_bytes

from .objects_contracts import (
    _STREAM_CHUNK_BYTES,
    AgeDecryptedReader,
    ObjectBackupArtifact,
    ObjectBackupError,
    ObjectInventoryRecord,
    ObjectRestoreReport,
    PortableObjectPartArtifact,
    S3ObjectRestoreClient,
    S3VersionClient,
    _normalize_etag,
)
from .objects_shared import (
    _fsync_directory,
    _private_directory,
    _private_file_writer,
    _records_content_sha256,
    _restore_not_found,
    _secure_staging,
    _sha256_file,
    _sha_text,
)
from .objects_verifier import ObjectBackupVerifier


class S3ObjectRestoreAdapter:
    """Restore exact inventory records into an isolated versioned target prefix."""

    def __init__(
        self,
        source_client: S3VersionClient,
        target_client: S3ObjectRestoreClient,
        *,
        source_bucket: str,
        source_bucket_reference: str,
        target_bucket: str,
        target_bucket_reference: str,
        target_prefix: str,
        restore_plan_id: str,
    ) -> None:
        values = (
            source_bucket,
            source_bucket_reference,
            target_bucket,
            target_bucket_reference,
            restore_plan_id,
        )
        if any(
            not value or any(char in value for char in ("\x00", "\r", "\n")) or len(value) > 255
            for value in values
        ):
            raise ValueError("object restore identity is invalid")
        normalized_prefix = target_prefix.strip("/")
        if (
            not normalized_prefix
            or len(normalized_prefix) > 512
            or len(normalized_prefix.encode("utf-8")) > 1024
            or any(char in normalized_prefix for char in ("\x00", "\r", "\n"))
        ):
            raise ValueError("object restore target prefix is invalid")
        self._source = source_client
        self._target = target_client
        self._source_bucket = source_bucket
        self._source_bucket_reference = source_bucket_reference
        self._target_bucket = target_bucket
        self._target_bucket_reference = target_bucket_reference
        self._target_prefix = normalized_prefix
        self._restore_plan_id = restore_plan_id

    def restore(
        self,
        artifact: ObjectBackupArtifact,
        *,
        source_prefix: str,
        staging_directory: Path,
        decryptor: AgeDecryptedReader | None = None,
    ) -> ObjectRestoreReport:
        staging = _secure_staging(staging_directory)
        if (
            len(source_prefix) > 512
            or len(source_prefix.encode("utf-8")) > 1024
            or any(char in source_prefix for char in ("\x00", "\r", "\n"))
        ):
            raise ObjectBackupError(
                "RESTORE_OBJECT_PREFIX_INVALID", "the signed source prefix is invalid"
            )
        try:
            versioning = self._target.get_bucket_versioning(Bucket=self._target_bucket)
        except Exception as exc:
            raise ObjectBackupError(
                "RESTORE_OBJECT_TARGET_UNAVAILABLE",
                "the restore target versioning state is unavailable",
            ) from exc
        if versioning.get("Status") != "Enabled":
            raise ObjectBackupError(
                "RESTORE_OBJECT_VERSIONING_REQUIRED",
                "the restore target must keep versioning enabled",
            )

        verifier = ObjectBackupVerifier()
        records = verifier.inventory_records(
            artifact,
            decryptor=decryptor,
            expected_bucket_reference=self._source_bucket_reference,
            expected_prefix=source_prefix,
        )
        parts = {part.logical_path: part for part in artifact.parts}
        restore_directory = _private_directory(staging, "restore-objects")
        target_versions: list[dict[str, object]] = []
        resumed = 0
        for record in records:
            target_key = self._target_key(record.object_key, source_prefix=source_prefix)
            existing_version = self._verify_target_optional(target_key, record)
            if existing_version is not None:
                resumed += 1
                target_versions.append(
                    {
                        "key": target_key,
                        "sha256": record.sha256,
                        "size_bytes": record.size_bytes,
                        "version_id": existing_version,
                    }
                )
                continue
            restored_file = self._materialize_record(
                record,
                artifact=artifact,
                parts=parts,
                verifier=verifier,
                restore_directory=restore_directory,
                decryptor=decryptor,
            )
            try:
                version_id = self._put_target(target_key, record, restored_file)
                verified_version = self._verify_target_required(
                    target_key,
                    record,
                    version_id=version_id,
                )
            finally:
                with suppress(FileNotFoundError):
                    restored_file.unlink()
            target_versions.append(
                {
                    "key": target_key,
                    "sha256": record.sha256,
                    "size_bytes": record.size_bytes,
                    "version_id": verified_version,
                }
            )
        _fsync_directory(restore_directory)
        return ObjectRestoreReport(
            target_bucket_reference=self._target_bucket_reference,
            target_prefix=self._target_prefix,
            object_count=len(records),
            total_bytes=sum(item.size_bytes for item in records),
            resumed_object_count=resumed,
            source_content_sha256=_records_content_sha256(records),
            target_version_set_sha256=hashlib.sha256(
                canonical_json_bytes(target_versions)
            ).hexdigest(),
        )

    def verify_restored(
        self,
        artifact: ObjectBackupArtifact,
        *,
        source_prefix: str,
        decryptor: AgeDecryptedReader | None = None,
    ) -> ObjectRestoreReport:
        """Read every mapped target version and compare it with signed inventory.

        This method has no create, copy, or overwrite path.  It is the object
        half of RST3-03 reconciliation after the independently checkpointed
        restore has reached ``READ_ONLY_READY``.
        """

        if (
            len(source_prefix) > 512
            or len(source_prefix.encode("utf-8")) > 1024
            or any(char in source_prefix for char in ("\x00", "\r", "\n"))
        ):
            raise ObjectBackupError(
                "RESTORE_OBJECT_PREFIX_INVALID", "the signed source prefix is invalid"
            )
        try:
            versioning = self._target.get_bucket_versioning(Bucket=self._target_bucket)
        except Exception as exc:
            raise ObjectBackupError(
                "RESTORE_OBJECT_TARGET_UNAVAILABLE",
                "the restore target versioning state is unavailable",
            ) from exc
        if versioning.get("Status") != "Enabled":
            raise ObjectBackupError(
                "RESTORE_OBJECT_VERSIONING_REQUIRED",
                "the restore target must keep versioning enabled",
            )
        records = ObjectBackupVerifier().inventory_records(
            artifact,
            decryptor=decryptor,
            expected_bucket_reference=self._source_bucket_reference,
            expected_prefix=source_prefix,
        )
        target_versions = []
        for record in records:
            target_key = self._target_key(record.object_key, source_prefix=source_prefix)
            version_id = self._verify_target_required(target_key, record, version_id=None)
            target_versions.append(
                {
                    "key": target_key,
                    "sha256": record.sha256,
                    "size_bytes": record.size_bytes,
                    "version_id": version_id,
                }
            )
        return ObjectRestoreReport(
            target_bucket_reference=self._target_bucket_reference,
            target_prefix=self._target_prefix,
            object_count=len(records),
            total_bytes=sum(item.size_bytes for item in records),
            resumed_object_count=len(records),
            source_content_sha256=_records_content_sha256(records),
            target_version_set_sha256=hashlib.sha256(
                canonical_json_bytes(target_versions)
            ).hexdigest(),
        )

    def verify_external(
        self,
        artifact: ObjectBackupArtifact,
        *,
        source_prefix: str,
        decryptor: AgeDecryptedReader | None = None,
    ) -> ObjectRestoreReport:
        """Stream-verify exact source versions when restore reuses external objects."""

        normalized_source = source_prefix.strip("/")
        if (
            not normalized_source
            or len(normalized_source) > 512
            or len(normalized_source.encode("utf-8")) > 1024
            or any(char in normalized_source for char in ("\x00", "\r", "\n"))
        ):
            raise ObjectBackupError(
                "RESTORE_OBJECT_PREFIX_INVALID", "the signed source prefix is invalid"
            )
        if (
            self._target_bucket_reference != self._source_bucket_reference
            or self._target_prefix != normalized_source
        ):
            raise ObjectBackupError(
                "RESTORE_OBJECT_TARGET_CONFLICT",
                "external reuse must retain the exact signed bucket and prefix",
            )
        try:
            versioning = self._source.get_bucket_versioning(Bucket=self._source_bucket)
        except Exception as exc:
            raise ObjectBackupError(
                "RESTORE_OBJECT_SOURCE_READ_FAILED",
                "the external source versioning state is unavailable",
            ) from exc
        if versioning.get("Status") != "Enabled":
            raise ObjectBackupError(
                "RESTORE_OBJECT_VERSIONING_REQUIRED",
                "the reused external bucket must keep versioning enabled",
            )
        records = ObjectBackupVerifier().inventory_records(
            artifact,
            decryptor=decryptor,
            expected_bucket_reference=self._source_bucket_reference,
            expected_prefix=source_prefix,
        )
        versions: list[dict[str, object]] = []
        for record in records:
            self._verify_external_record(record)
            versions.append(
                {
                    "key": record.object_key,
                    "sha256": record.sha256,
                    "size_bytes": record.size_bytes,
                    "version_id": record.version_id,
                }
            )
        return ObjectRestoreReport(
            target_bucket_reference=self._source_bucket_reference,
            target_prefix=normalized_source,
            object_count=len(records),
            total_bytes=sum(item.size_bytes for item in records),
            resumed_object_count=len(records),
            source_content_sha256=_records_content_sha256(records),
            target_version_set_sha256=hashlib.sha256(canonical_json_bytes(versions)).hexdigest(),
        )

    def _verify_external_record(self, record: ObjectInventoryRecord) -> None:
        try:
            response = self._source.get_object(
                Bucket=self._source_bucket,
                Key=record.object_key,
                VersionId=record.version_id,
            )
        except Exception as exc:
            raise ObjectBackupError(
                "RESTORE_OBJECT_SOURCE_READ_FAILED",
                "an exact external object version could not be read",
            ) from exc
        body = response.get("Body")
        try:
            etag = response.get("ETag")
            normalized_etag = _normalize_etag(etag) if isinstance(etag, str) else None
        except ValueError:
            normalized_etag = None
        if (
            response.get("VersionId") != record.version_id
            or response.get("ContentLength") != record.size_bytes
            or normalized_etag != record.etag
            or body is None
            or not callable(getattr(body, "read", None))
        ):
            close = getattr(body, "close", None)
            if callable(close):
                close()
            raise ObjectBackupError(
                "RESTORE_OBJECT_SOURCE_RESPONSE_INVALID",
                "an exact external object-version response is malformed",
            )
        digest = hashlib.sha256()
        count = 0
        try:
            while chunk := body.read(_STREAM_CHUNK_BYTES):
                if not isinstance(chunk, bytes):
                    raise ObjectBackupError(
                        "RESTORE_OBJECT_SOURCE_RESPONSE_INVALID",
                        "an exact external object returned non-byte content",
                    )
                count += len(chunk)
                if count > record.size_bytes:
                    raise ObjectBackupError(
                        "RESTORE_OBJECT_SOURCE_RESPONSE_INVALID",
                        "an exact external object exceeded its signed size",
                    )
                digest.update(chunk)
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
        if count != record.size_bytes or digest.hexdigest() != record.sha256:
            raise ObjectBackupError(
                "RESTORE_OBJECT_CONTENT_MISMATCH",
                "the reused external object differs from signed inventory bytes",
            )

    def _target_key(self, source_key: str, *, source_prefix: str) -> str:
        normalized_source = source_prefix.rstrip("/")
        if normalized_source:
            required = normalized_source + "/"
            if not source_key.startswith(required):
                raise ObjectBackupError(
                    "RESTORE_OBJECT_SOURCE_PREFIX_MISMATCH",
                    "an inventory object is outside the signed source prefix",
                )
            relative = source_key[len(required) :]
        else:
            relative = source_key
        if not relative:
            raise ObjectBackupError(
                "RESTORE_OBJECT_SOURCE_PREFIX_MISMATCH",
                "an inventory object has no target-relative key",
            )
        target_key = f"{self._target_prefix}/{relative}"
        if len(target_key.encode("utf-8")) > 1024:
            raise ObjectBackupError(
                "RESTORE_OBJECT_TARGET_KEY_INVALID", "a mapped target key is oversized"
            )
        return target_key

    def _materialize_record(
        self,
        record: ObjectInventoryRecord,
        *,
        artifact: ObjectBackupArtifact,
        parts: Mapping[str, PortableObjectPartArtifact],
        verifier: ObjectBackupVerifier,
        restore_directory: Path,
        decryptor: AgeDecryptedReader | None,
    ) -> Path:
        destination = restore_directory / f"object-{record.ordinal:08d}.bin"
        if destination.exists() or destination.is_symlink():
            size, digest = _sha256_file(destination)
            info = destination.stat()
            if (
                destination.is_symlink()
                or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077
                or size != record.size_bytes
                or digest != record.sha256
            ):
                raise ObjectBackupError(
                    "RESTORE_OBJECT_STAGING_MISMATCH",
                    "a resumed object staging file differs from inventory",
                )
            return destination
        filesystem = os.statvfs(restore_directory)
        available = filesystem.f_bavail * filesystem.f_frsize
        required = (record.size_bytes * 130 + 99) // 100
        if available < required:
            raise ObjectBackupError(
                "RESTORE_OBJECT_STAGING_CAPACITY_INSUFFICIENT",
                "object reconstruction lacks thirty-percent staging headroom",
            )
        temporary = restore_directory / f".{destination.name}.{os.getpid()}.partial"
        if temporary.exists() or temporary.is_symlink():
            raise ObjectBackupError(
                "RESTORE_OBJECT_STAGING_CONFLICT",
                "an object reconstruction is already active",
            )
        try:
            with _private_file_writer(temporary) as output:
                if artifact.inventory.mode == "snapshot":
                    self._read_snapshot_record(record, output)
                else:
                    if decryptor is None:
                        raise ObjectBackupError(
                            "BACKUP_OBJECT_AGE_IDENTITY_REQUIRED",
                            "portable object restore requires an age identity",
                        )
                    for segment in record.segments:
                        part = parts.get(segment.part_path)
                        if part is None:
                            raise ObjectBackupError(
                                "BACKUP_OBJECT_INVENTORY_PART_MISMATCH",
                                "a portable restore part is missing",
                            )
                        with verifier._part_payload_reader(part, decryptor) as payload:
                            while chunk := payload.read(_STREAM_CHUNK_BYTES):
                                output.write(chunk)
            size, digest = _sha256_file(temporary)
            if size != record.size_bytes or digest != record.sha256:
                raise ObjectBackupError(
                    "RESTORE_OBJECT_CONTENT_MISMATCH",
                    "reconstructed object bytes differ from signed inventory",
                )
            temporary.replace(destination)
            _fsync_directory(restore_directory)
            return destination
        except BaseException:
            with suppress(FileNotFoundError):
                temporary.unlink()
            raise

    def _read_snapshot_record(self, record: ObjectInventoryRecord, output: BinaryIO) -> None:
        try:
            response = self._source.get_object(
                Bucket=self._source_bucket,
                Key=record.object_key,
                VersionId=record.version_id,
            )
        except Exception as exc:
            raise ObjectBackupError(
                "RESTORE_OBJECT_SOURCE_READ_FAILED",
                "an exact source object version could not be read",
            ) from exc
        body = response.get("Body")
        try:
            etag = response.get("ETag")
            normalized_etag = _normalize_etag(etag) if isinstance(etag, str) else None
        except ValueError:
            normalized_etag = None
        if (
            response.get("VersionId") != record.version_id
            or response.get("ContentLength") != record.size_bytes
            or normalized_etag != record.etag
            or body is None
            or not callable(getattr(body, "read", None))
        ):
            close = getattr(body, "close", None)
            if callable(close):
                close()
            raise ObjectBackupError(
                "RESTORE_OBJECT_SOURCE_RESPONSE_INVALID",
                "an exact source object-version response is malformed",
            )
        count = 0
        try:
            while chunk := body.read(_STREAM_CHUNK_BYTES):
                if not isinstance(chunk, bytes):
                    raise ObjectBackupError(
                        "RESTORE_OBJECT_SOURCE_RESPONSE_INVALID",
                        "an exact source object returned non-byte content",
                    )
                count += len(chunk)
                if count > record.size_bytes:
                    raise ObjectBackupError(
                        "RESTORE_OBJECT_SOURCE_RESPONSE_INVALID",
                        "an exact source object exceeded its signed size",
                    )
                output.write(chunk)
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
        if count != record.size_bytes:
            raise ObjectBackupError(
                "RESTORE_OBJECT_SOURCE_RESPONSE_INVALID",
                "an exact source object was truncated",
            )

    def _put_target(
        self,
        target_key: str,
        record: ObjectInventoryRecord,
        source: Path,
    ) -> str:
        checksum = base64.b64encode(bytes.fromhex(record.sha256)).decode("ascii")
        try:
            with source.open("rb") as stream:
                response = self._target.put_object(
                    Bucket=self._target_bucket,
                    Key=target_key,
                    Body=stream,
                    ContentLength=record.size_bytes,
                    ChecksumSHA256=checksum,
                    IfNoneMatch="*",
                    Metadata={
                        "hc-restore-plan": self._restore_plan_id,
                        "hc-source-sha256": record.sha256,
                        "hc-source-version-sha256": _sha_text(record.version_id),
                    },
                )
        except Exception as exc:
            existing = self._verify_target_optional(target_key, record)
            if existing is not None:
                return existing
            raise ObjectBackupError(
                "RESTORE_OBJECT_TARGET_WRITE_FAILED",
                "a target object could not be created without overwrite",
            ) from exc
        version_id = response.get("VersionId")
        if not isinstance(version_id, str) or version_id == "null" or not version_id:
            raise ObjectBackupError(
                "RESTORE_OBJECT_TARGET_RESPONSE_INVALID",
                "the target did not return an immutable object version",
            )
        return version_id

    def _verify_target_optional(
        self,
        target_key: str,
        record: ObjectInventoryRecord,
    ) -> str | None:
        try:
            return self._verify_target_required(target_key, record, version_id=None)
        except ObjectBackupError as exc:
            if exc.code == "RESTORE_OBJECT_TARGET_MISSING":
                return None
            raise

    def _verify_target_required(
        self,
        target_key: str,
        record: ObjectInventoryRecord,
        *,
        version_id: str | None,
    ) -> str:
        request: dict[str, object] = {"Bucket": self._target_bucket, "Key": target_key}
        if version_id is not None:
            request["VersionId"] = version_id
        try:
            head = self._target.head_object(**request)
        except Exception as exc:
            if _restore_not_found(exc):
                raise ObjectBackupError(
                    "RESTORE_OBJECT_TARGET_MISSING", "the target object is absent"
                ) from exc
            raise ObjectBackupError(
                "RESTORE_OBJECT_TARGET_READ_FAILED",
                "target object evidence could not be read",
            ) from exc
        observed_version = head.get("VersionId")
        raw_metadata = head.get("Metadata")
        metadata = (
            {str(key).lower(): str(value) for key, value in raw_metadata.items()}
            if isinstance(raw_metadata, Mapping)
            else {}
        )
        if (
            not isinstance(observed_version, str)
            or not observed_version
            or observed_version == "null"
            or (version_id is not None and observed_version != version_id)
            or head.get("ContentLength") != record.size_bytes
            or metadata.get("hc-restore-plan") != self._restore_plan_id
            or metadata.get("hc-source-sha256") != record.sha256
            or metadata.get("hc-source-version-sha256") != _sha_text(record.version_id)
        ):
            raise ObjectBackupError(
                "RESTORE_OBJECT_TARGET_CONFLICT",
                "an existing target object differs from this exact restore",
            )
        try:
            response = self._target.get_object(
                Bucket=self._target_bucket,
                Key=target_key,
                VersionId=observed_version,
            )
            body = response.get("Body")
            if (
                response.get("VersionId") != observed_version
                or response.get("ContentLength") != record.size_bytes
                or body is None
                or not callable(getattr(body, "read", None))
            ):
                raise ObjectBackupError(
                    "RESTORE_OBJECT_TARGET_RESPONSE_INVALID",
                    "the target object-version response is malformed",
                )
            digest = hashlib.sha256()
            count = 0
            try:
                while chunk := body.read(_STREAM_CHUNK_BYTES):
                    if not isinstance(chunk, bytes):
                        raise ObjectBackupError(
                            "RESTORE_OBJECT_TARGET_RESPONSE_INVALID",
                            "the target object returned non-byte content",
                        )
                    count += len(chunk)
                    digest.update(chunk)
            finally:
                close = getattr(body, "close", None)
                if callable(close):
                    close()
        except ObjectBackupError:
            raise
        except Exception as exc:
            raise ObjectBackupError(
                "RESTORE_OBJECT_TARGET_READ_FAILED",
                "the target object version could not be verified",
            ) from exc
        if count != record.size_bytes or digest.hexdigest() != record.sha256:
            raise ObjectBackupError(
                "RESTORE_OBJECT_TARGET_CONFLICT",
                "an existing target object differs from signed inventory bytes",
            )
        return observed_version
