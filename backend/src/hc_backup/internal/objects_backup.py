"""S3 version-aware snapshot and portable object backup adapter."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import suppress
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from threading import Lock
from typing import Any, BinaryIO, Literal, cast

from hc_backup.internal.postgresql_contracts import MaintenanceBackupLease

from .objects_backup_parts import _S3ObjectBackupPartsMixin
from .objects_contracts import (
    _CHECKPOINT_NAME,
    _MAX_LIST_PAGES,
    _MAX_OBJECT_COUNT,
    _PART_OUTPUT_OVERHEAD_BYTES,
    _STREAM_CHUNK_BYTES,
    AgeEncryptedWriter,
    AgeRecipient,
    ObjectBackupArtifact,
    ObjectBackupError,
    ObjectInventoryArtifact,
    ObjectInventoryHeader,
    ObjectInventoryRecord,
    PortableObjectPartArtifact,
    S3VersionClient,
    _normalize_etag,
)
from .objects_shared import (
    _atomic_json,
    _CheckpointRecord,
    _coordinate,
    _fsync_directory,
    _ListedObject,
    _PartPlan,
    _PortableCheckpoint,
    _secure_staging,
)


class S3ObjectBackupAdapter(_S3ObjectBackupPartsMixin):
    """Create exact-version snapshot inventories and resumable portable parts."""

    def __init__(
        self,
        client: S3VersionClient,
        *,
        bucket: str,
        bucket_reference: str,
        provider: Literal["s3_compatible", "aws_s3", "aliyun_oss"] = "s3_compatible",
        max_workers: int = 4,
        retry_attempts: int = 3,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        if not bucket or len(bucket) > 255 or any(char in bucket for char in ("\x00", "\r", "\n")):
            raise ValueError("object backup bucket is invalid")
        if (
            not bucket_reference
            or len(bucket_reference) > 255
            or any(char in bucket_reference for char in ("\x00", "\r", "\n"))
        ):
            raise ValueError("object backup bucket reference is invalid")
        if max_workers < 1 or max_workers > 32:
            raise ValueError("object backup worker count must be between 1 and 32")
        if retry_attempts < 1 or retry_attempts > 10:
            raise ValueError("object backup retry attempts must be between 1 and 10")
        self._client = client
        self._bucket = bucket
        self._bucket_reference = bucket_reference
        self._provider = provider
        self._max_workers = max_workers
        self._retry_attempts = retry_attempts
        self._sleeper = sleeper

    def create_snapshot(
        self,
        *,
        lease: MaintenanceBackupLease,
        lease_verifier: Callable[[MaintenanceBackupLease], None],
        staging_directory: Path,
        prefix: str = "",
        inventory_name: str = "inventory.jsonl.zst",
    ) -> ObjectBackupArtifact:
        staging = _secure_staging(staging_directory)
        logical_path = self._inventory_logical_path(inventory_name, portable=False)
        destination = self._artifact_destination(staging, logical_path)
        self._reject_existing(destination)
        self._verify_lease(lease, lease_verifier)
        records, coordinate = self._capture_records(prefix)
        self._verify_lease(lease, lease_verifier)
        header = ObjectInventoryHeader(
            mode="snapshot",
            provider=self._provider,
            bucket_reference=self._bucket_reference,
            prefix=prefix,
            consistency_coordinate=coordinate,
            object_count=len(records),
            total_bytes=sum(record.size_bytes for record in records),
        )
        size, digest = self._write_inventory(
            destination,
            header=header,
            records=records,
            encryptor=None,
        )
        inventory = ObjectInventoryArtifact(
            path=destination,
            logical_path=logical_path,
            mode="snapshot",
            media_type="application/vnd.hc.object-inventory.v1+jsonl+zstd",
            client_side_encryption="repository_kms_only",
            size_bytes=size,
            sha256=digest,
            consistency_coordinate=coordinate,
            object_count=len(records),
            total_bytes=sum(record.size_bytes for record in records),
        )
        return ObjectBackupArtifact(inventory=inventory, resumed_part_count=0)

    def create_portable(
        self,
        *,
        lease: MaintenanceBackupLease,
        lease_verifier: Callable[[MaintenanceBackupLease], None],
        staging_directory: Path,
        encryptor: AgeEncryptedWriter,
        age_recipient: AgeRecipient,
        prefix: str = "",
        max_part_bytes: int = 512 * 1024 * 1024,
        inventory_name: str = "inventory.jsonl.zst.age",
        checkpoint_name: str = _CHECKPOINT_NAME,
    ) -> ObjectBackupArtifact:
        if max_part_bytes < 256 * 1024:
            raise ObjectBackupError(
                "BACKUP_OBJECT_PART_LIMIT_INVALID",
                "the portable part upper bound must be at least 256 KiB",
            )
        if max_part_bytes <= _PART_OUTPUT_OVERHEAD_BYTES:
            raise ObjectBackupError(
                "BACKUP_OBJECT_PART_LIMIT_INVALID",
                "the portable part upper bound leaves no payload capacity",
            )
        if (
            not checkpoint_name
            or checkpoint_name in {".", ".."}
            or "/" in checkpoint_name
            or "\\" in checkpoint_name
        ):
            raise ObjectBackupError(
                "BACKUP_OBJECT_PATH_INVALID", "the portable checkpoint name is invalid"
            )
        staging = _secure_staging(staging_directory)
        logical_inventory_path = self._inventory_logical_path(inventory_name, portable=True)
        inventory_destination = self._artifact_destination(staging, logical_inventory_path)
        self._reject_existing(inventory_destination)
        checkpoint_path = staging / checkpoint_name
        if checkpoint_path.is_symlink():
            raise ObjectBackupError(
                "BACKUP_OBJECT_STAGING_CONFLICT", "the portable checkpoint path is unsafe"
            )

        self._verify_lease(lease, lease_verifier)
        records, coordinate = self._capture_records(prefix)
        recipient_sha256 = hashlib.sha256(age_recipient.encode("ascii")).hexdigest()
        plans = self._part_plans(records, max_part_bytes=max_part_bytes)
        checkpoint_records = tuple(
            _CheckpointRecord(
                object_key=record.object_key,
                version_id=record.version_id,
                etag=record.etag,
                size_bytes=record.size_bytes,
                sha256=record.sha256,
                last_modified=record.last_modified,
            )
            for record in records
        )
        expected_checkpoint = _PortableCheckpoint(
            consistency_coordinate=coordinate,
            age_recipient_sha256=recipient_sha256,
            max_part_bytes=max_part_bytes,
            inventory_logical_path=logical_inventory_path,
            records=checkpoint_records,
            plans=plans,
        )
        checkpoint = self._load_or_create_checkpoint(checkpoint_path, expected_checkpoint)
        completed: dict[int, PortableObjectPartArtifact] = {
            part.part_number: part for part in checkpoint.completed_parts
        }
        resumed = len(completed)
        for part in completed.values():
            self._verify_part_file(part, max_part_bytes=max_part_bytes)

        checkpoint_lock = Lock()
        failure: BaseException | None = None
        futures: dict[Future[PortableObjectPartArtifact], _PartPlan] = {}
        with ThreadPoolExecutor(max_workers=self._max_workers) as executor:
            for plan in plans:
                if plan.part_number in completed:
                    continue
                destination = self._artifact_destination(staging, plan.logical_path)
                if destination.exists() or destination.is_symlink():
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_RESUME_CONFLICT",
                        "an uncheckpointed portable part already exists",
                    )
                record = records[plan.object_ordinal]
                future = executor.submit(
                    self._create_part,
                    plan,
                    record,
                    destination=destination,
                    encryptor=encryptor,
                    max_part_bytes=max_part_bytes,
                )
                futures[future] = plan
            for future in as_completed(futures):
                try:
                    part = future.result()
                    with checkpoint_lock:
                        completed[part.part_number] = part
                        current = expected_checkpoint.model_copy(
                            update={
                                "completed_parts": tuple(
                                    completed[number] for number in sorted(completed)
                                )
                            }
                        )
                        _atomic_json(checkpoint_path, current)
                except BaseException as exc:
                    failure = failure or exc
        if failure is not None:
            if isinstance(failure, ObjectBackupError):
                raise failure
            raise ObjectBackupError(
                "BACKUP_OBJECT_PORTABLE_CREATE_FAILED",
                "a portable object part could not be created",
            ) from failure

        parts = tuple(completed[number] for number in sorted(completed))
        if len(parts) != len(plans):
            raise ObjectBackupError(
                "BACKUP_OBJECT_CHECKPOINT_INVALID",
                "the portable checkpoint does not contain every planned part",
            )
        records_with_segments = self._attach_segments(records, parts)
        self._verify_current_capture(prefix, records)
        self._verify_lease(lease, lease_verifier)
        header = ObjectInventoryHeader(
            mode="portable",
            provider=self._provider,
            bucket_reference=self._bucket_reference,
            prefix=prefix,
            consistency_coordinate=coordinate,
            object_count=len(records_with_segments),
            total_bytes=sum(record.size_bytes for record in records_with_segments),
            max_part_bytes=max_part_bytes,
            age_recipient_sha256=recipient_sha256,
        )
        inventory_size, inventory_digest = self._write_inventory(
            inventory_destination,
            header=header,
            records=records_with_segments,
            encryptor=encryptor,
        )
        with suppress(FileNotFoundError):
            checkpoint_path.unlink()
        _fsync_directory(staging)
        inventory = ObjectInventoryArtifact(
            path=inventory_destination,
            logical_path=logical_inventory_path,
            mode="portable",
            media_type="application/vnd.hc.object-inventory.v1+jsonl+zstd+age",
            client_side_encryption="age_x25519_v1",
            size_bytes=inventory_size,
            sha256=inventory_digest,
            consistency_coordinate=coordinate,
            object_count=len(records_with_segments),
            total_bytes=sum(record.size_bytes for record in records_with_segments),
        )
        return ObjectBackupArtifact(
            inventory=inventory,
            parts=parts,
            resumed_part_count=resumed,
            max_part_bytes=max_part_bytes,
            age_recipient_sha256=recipient_sha256,
        )

    @staticmethod
    def _verify_lease(
        lease: MaintenanceBackupLease,
        verifier: Callable[[MaintenanceBackupLease], None],
    ) -> None:
        try:
            verifier(lease)
        except ObjectBackupError:
            raise
        except Exception as exc:
            raise ObjectBackupError(
                "BACKUP_OBJECT_FENCE_REJECTED",
                "the object backup Job does not own the maintenance fence",
            ) from exc

    def _retry(self, code: str, operation: Callable[[], Any]) -> Any:
        last_error: BaseException | None = None
        for attempt in range(self._retry_attempts):
            try:
                return operation()
            except ObjectBackupError:
                raise
            except Exception as exc:
                last_error = exc
                if attempt + 1 < self._retry_attempts:
                    self._sleeper(min(0.1 * (2**attempt), 1.0))
        raise ObjectBackupError(
            code, "an S3 object backup operation exhausted retries"
        ) from last_error

    def _assert_versioning(self) -> None:
        response = cast(
            Mapping[str, Any],
            self._retry(
                "BACKUP_OBJECT_SOURCE_READ_FAILED",
                lambda: self._client.get_bucket_versioning(Bucket=self._bucket),
            ),
        )
        if response.get("Status") != "Enabled":
            raise ObjectBackupError(
                "BACKUP_OBJECT_VERSIONING_REQUIRED",
                "the source object bucket must have versioning enabled",
            )

    def _assert_no_multipart(self, prefix: str) -> None:
        key_marker: str | None = None
        upload_marker: str | None = None
        page_count = 0
        while True:
            page_count += 1
            if page_count > _MAX_LIST_PAGES:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                    "the multipart inventory exceeds its bounded page count",
                )
            request: dict[str, object] = {
                "Bucket": self._bucket,
                "Prefix": prefix,
                "MaxUploads": 1000,
            }
            if key_marker is not None:
                request["KeyMarker"] = key_marker
            if upload_marker is not None:
                request["UploadIdMarker"] = upload_marker
            response = cast(
                Mapping[str, Any],
                self._retry(
                    "BACKUP_OBJECT_SOURCE_READ_FAILED",
                    partial(self._client.list_multipart_uploads, **request),
                ),
            )
            uploads = response.get("Uploads", ())
            if not isinstance(uploads, Sequence) or isinstance(uploads, (str, bytes)):
                raise ObjectBackupError(
                    "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                    "the multipart inventory response is malformed",
                )
            if uploads:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_MULTIPART_INCOMPLETE",
                    "the source prefix contains an incomplete multipart upload",
                )
            truncated = response.get("IsTruncated", False)
            if not isinstance(truncated, bool):
                raise ObjectBackupError(
                    "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                    "the multipart inventory truncation flag is malformed",
                )
            if not truncated:
                return
            next_key = response.get("NextKeyMarker")
            next_upload = response.get("NextUploadIdMarker")
            if not isinstance(next_key, str) or not isinstance(next_upload, str):
                raise ObjectBackupError(
                    "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                    "the multipart inventory cursor is malformed",
                )
            if (next_key, next_upload) == (key_marker, upload_marker):
                raise ObjectBackupError(
                    "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                    "the multipart inventory cursor did not advance",
                )
            key_marker = next_key
            upload_marker = next_upload

    def _list_current_versions(self, prefix: str) -> tuple[_ListedObject, ...]:
        self._assert_versioning()
        self._assert_no_multipart(prefix)
        key_marker: str | None = None
        version_marker: str | None = None
        current: dict[str, _ListedObject] = {}
        deleted: set[str] = set()
        scanned_entries = 0
        page_count = 0
        while True:
            page_count += 1
            if page_count > _MAX_LIST_PAGES:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_INVENTORY_TOO_LARGE",
                    "the object version inventory exceeds its bounded page count",
                )
            request: dict[str, object] = {
                "Bucket": self._bucket,
                "Prefix": prefix,
                "MaxKeys": 1000,
            }
            if key_marker is not None:
                request["KeyMarker"] = key_marker
            if version_marker is not None:
                request["VersionIdMarker"] = version_marker
            response = cast(
                Mapping[str, Any],
                self._retry(
                    "BACKUP_OBJECT_SOURCE_READ_FAILED",
                    partial(self._client.list_object_versions, **request),
                ),
            )
            raw_versions = response.get("Versions", ())
            raw_markers = response.get("DeleteMarkers", ())
            if (
                not isinstance(raw_versions, Sequence)
                or isinstance(raw_versions, (str, bytes))
                or not isinstance(raw_markers, Sequence)
                or isinstance(raw_markers, (str, bytes))
            ):
                raise ObjectBackupError(
                    "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                    "the object version inventory response is malformed",
                )
            scanned_entries += len(raw_versions) + len(raw_markers)
            if scanned_entries > _MAX_OBJECT_COUNT:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_INVENTORY_TOO_LARGE",
                    "the source version entry count exceeds the bounded inventory contract",
                )
            for raw in raw_markers:
                if not isinstance(raw, Mapping):
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                        "an object delete marker is malformed",
                    )
                latest = raw.get("IsLatest")
                if not isinstance(latest, bool):
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                        "an object delete marker has a malformed latest flag",
                    )
                if latest:
                    key = raw.get("Key")
                    if not isinstance(key, str) or not key.startswith(prefix):
                        raise ObjectBackupError(
                            "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                            "an object delete marker is outside the requested prefix",
                        )
                    deleted.add(key)
            for raw in raw_versions:
                if not isinstance(raw, Mapping):
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                        "an object version entry is malformed",
                    )
                latest = raw.get("IsLatest")
                if not isinstance(latest, bool):
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                        "an object version entry has a malformed latest flag",
                    )
                if not latest:
                    continue
                key = raw.get("Key")
                version_id = raw.get("VersionId")
                etag = raw.get("ETag")
                size = raw.get("Size")
                modified = raw.get("LastModified")
                if (
                    not isinstance(key, str)
                    or not key.startswith(prefix)
                    or not isinstance(version_id, str)
                    or not isinstance(etag, str)
                    or not isinstance(size, int)
                    or isinstance(size, bool)
                    or not isinstance(modified, datetime)
                    or modified.tzinfo is None
                    or modified.utcoffset() is None
                ):
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                        "an object version entry is incomplete",
                    )
                if key in current:
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                        "the source returned duplicate current object versions",
                    )
                try:
                    current[key] = _ListedObject(
                        object_key=key,
                        version_id=version_id,
                        etag=etag,
                        size_bytes=size,
                        last_modified=modified.astimezone(timezone.utc),
                    )
                except Exception as exc:
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                        "an object version entry violates the strict source contract",
                    ) from exc
                if len(current) > _MAX_OBJECT_COUNT:
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_INVENTORY_TOO_LARGE",
                        "the source object count exceeds the bounded inventory contract",
                    )
            truncated = response.get("IsTruncated", False)
            if not isinstance(truncated, bool):
                raise ObjectBackupError(
                    "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                    "the object version inventory truncation flag is malformed",
                )
            if not truncated:
                break
            next_key = response.get("NextKeyMarker")
            next_version = response.get("NextVersionIdMarker")
            if not isinstance(next_key, str) or not isinstance(next_version, str):
                raise ObjectBackupError(
                    "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                    "the object version inventory cursor is malformed",
                )
            if (next_key, next_version) == (key_marker, version_marker):
                raise ObjectBackupError(
                    "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                    "the object version inventory cursor did not advance",
                )
            key_marker = next_key
            version_marker = next_version
        if deleted & set(current):
            raise ObjectBackupError(
                "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                "an object cannot have both a current version and current delete marker",
            )
        for key in deleted:
            current.pop(key, None)
        return tuple(current[key] for key in sorted(current))

    def _capture_records(self, prefix: str) -> tuple[tuple[ObjectInventoryRecord, ...], str]:
        if (
            len(prefix) > 512
            or len(prefix.encode("utf-8")) > 1024
            or any(char in prefix for char in ("\x00", "\r", "\n"))
        ):
            raise ObjectBackupError(
                "BACKUP_OBJECT_PREFIX_INVALID", "the object backup prefix is invalid"
            )
        before = self._list_current_versions(prefix)
        records_by_ordinal: dict[int, ObjectInventoryRecord] = {}
        futures: dict[Future[ObjectInventoryRecord], int] = {}
        with ThreadPoolExecutor(max_workers=self._max_workers) as executor:
            for ordinal, item in enumerate(before):
                futures[executor.submit(self._hash_object, ordinal, item)] = ordinal
            for future in as_completed(futures):
                record = future.result()
                records_by_ordinal[record.ordinal] = record
        records = tuple(records_by_ordinal[index] for index in range(len(before)))
        self._verify_current_capture(prefix, records)
        return records, _coordinate(records)

    def _verify_current_capture(
        self, prefix: str, records: Sequence[ObjectInventoryRecord]
    ) -> None:
        after = self._list_current_versions(prefix)
        expected = tuple(
            (
                record.object_key,
                record.version_id,
                record.etag,
                record.size_bytes,
                record.last_modified,
            )
            for record in records
        )
        observed = tuple(
            (
                item.object_key,
                item.version_id,
                item.etag,
                item.size_bytes,
                item.last_modified,
            )
            for item in after
        )
        if observed != expected:
            raise ObjectBackupError(
                "BACKUP_OBJECT_VERSION_SET_CHANGED",
                "the current object version set changed during the backup window",
            )

    def _hash_object(self, ordinal: int, item: _ListedObject) -> ObjectInventoryRecord:
        size, digest = self._read_version(item, offset=0, length=item.size_bytes, sink=None)
        if size != item.size_bytes:
            raise ObjectBackupError(
                "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                "an exact object version returned the wrong byte length",
            )
        return ObjectInventoryRecord(
            ordinal=ordinal,
            object_key=item.object_key,
            version_id=item.version_id,
            etag=item.etag,
            size_bytes=item.size_bytes,
            sha256=digest,
            last_modified=item.last_modified,
        )

    def _read_version(
        self,
        item: _ListedObject | ObjectInventoryRecord,
        *,
        offset: int,
        length: int,
        sink: BinaryIO | None,
    ) -> tuple[int, str]:
        def read_once() -> tuple[int, str]:
            request: dict[str, object] = {
                "Bucket": self._bucket,
                "Key": item.object_key,
                "VersionId": item.version_id,
            }
            if length > 0 and (offset != 0 or length != item.size_bytes):
                request["Range"] = f"bytes={offset}-{offset + length - 1}"
            response = self._client.get_object(**request)
            version_id = response.get("VersionId")
            etag = response.get("ETag")
            content_length = response.get("ContentLength")
            body = response.get("Body")
            try:
                normalized_etag = _normalize_etag(etag) if isinstance(etag, str) else None
            except ValueError:
                normalized_etag = None
            if (
                version_id != item.version_id
                or normalized_etag != item.etag
                or content_length != length
                or isinstance(content_length, bool)
                or body is None
                or not callable(getattr(body, "read", None))
            ):
                close = getattr(body, "close", None)
                if callable(close):
                    close()
                raise ObjectBackupError(
                    "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                    "an exact object-version response is malformed",
                )
            digest = hashlib.sha256()
            count = 0
            try:
                while chunk := body.read(_STREAM_CHUNK_BYTES):
                    if not isinstance(chunk, bytes):
                        raise ObjectBackupError(
                            "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                            "an object-version body returned non-byte content",
                        )
                    digest.update(chunk)
                    count += len(chunk)
                    if sink is not None:
                        sink.write(chunk)
            finally:
                close = getattr(body, "close", None)
                if callable(close):
                    close()
            if count != length:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                    "an exact object-version body was truncated",
                )
            return count, digest.hexdigest()

        if sink is not None:
            return read_once()
        return cast(
            tuple[int, str],
            self._retry("BACKUP_OBJECT_SOURCE_READ_FAILED", read_once),
        )
