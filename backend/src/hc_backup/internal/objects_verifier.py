"""Independent verifier for encrypted portable parts and version inventories."""

from __future__ import annotations

import hashlib
import io
import stat
import tarfile
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, BinaryIO, cast

from .objects_backup import S3ObjectBackupAdapter
from .objects_contracts import (
    _MAX_INVENTORY_LINE_BYTES,
    _MAX_OBJECT_COUNT,
    _STREAM_CHUNK_BYTES,
    AgeDecryptedReader,
    ObjectBackupArtifact,
    ObjectBackupError,
    ObjectBackupVerificationReport,
    ObjectInventoryArtifact,
    ObjectInventoryHeader,
    ObjectInventoryRecord,
    PortableObjectPartArtifact,
)
from .objects_shared import (
    _binary_file_reader,
    _coordinate,
    _load_json_strict,
    _records_content_sha256,
    _sha256_file,
)


class ObjectBackupVerifier:
    """Verify inventory/part hashes and reconstruct portable content hashes."""

    def inventory_records(
        self,
        artifact: ObjectBackupArtifact,
        *,
        decryptor: AgeDecryptedReader | None = None,
        expected_bucket_reference: str | None = None,
        expected_prefix: str | None = None,
    ) -> tuple[ObjectInventoryRecord, ...]:
        """Return strict records after verifying the complete backup artifact."""

        self.verify(artifact, decryptor=decryptor)
        return self._read_inventory(
            artifact.inventory,
            decryptor=decryptor,
            expected_bucket_reference=expected_bucket_reference,
            expected_prefix=expected_prefix,
        )

    def inventory_document(
        self,
        inventory: ObjectInventoryArtifact,
        *,
        decryptor: AgeDecryptedReader | None = None,
        expected_bucket_reference: str | None = None,
        expected_prefix: str | None = None,
    ) -> tuple[ObjectInventoryHeader, tuple[ObjectInventoryRecord, ...]]:
        """Read a strict inventory before portable part receipts are reconstructed."""

        self._verify_inventory_file(inventory)
        return self._read_inventory_document(
            inventory,
            decryptor=decryptor,
            expected_bucket_reference=expected_bucket_reference,
            expected_prefix=expected_prefix,
        )

    def verify(
        self,
        artifact: ObjectBackupArtifact,
        *,
        decryptor: AgeDecryptedReader | None = None,
    ) -> ObjectBackupVerificationReport:
        self._verify_inventory_file(artifact.inventory)
        if artifact.inventory.mode == "portable" and decryptor is None:
            raise ObjectBackupError(
                "BACKUP_OBJECT_AGE_IDENTITY_REQUIRED",
                "portable verification requires an external age identity",
            )
        records = self._read_inventory(
            artifact.inventory,
            decryptor=decryptor,
        )
        if artifact.inventory.mode == "snapshot":
            if any(record.segments for record in records):
                raise ObjectBackupError(
                    "BACKUP_OBJECT_INVENTORY_INVALID",
                    "a snapshot inventory cannot reference portable parts",
                )
            return ObjectBackupVerificationReport(
                mode="snapshot",
                consistency_coordinate=artifact.inventory.consistency_coordinate,
                object_count=len(records),
                total_bytes=sum(record.size_bytes for record in records),
                verified_part_count=0,
                content_sha256=_records_content_sha256(records),
            )

        assert decryptor is not None
        assert artifact.max_part_bytes is not None
        parts_by_path = {part.logical_path: part for part in artifact.parts}
        expected_paths = {segment.part_path for record in records for segment in record.segments}
        if expected_paths != set(parts_by_path) or len(expected_paths) != len(artifact.parts):
            raise ObjectBackupError(
                "BACKUP_OBJECT_INVENTORY_PART_MISMATCH",
                "the portable inventory and part receipt do not close over the same paths",
            )
        for part in artifact.parts:
            S3ObjectBackupAdapter._verify_part_file(
                part,
                max_part_bytes=artifact.max_part_bytes,
            )

        part_order = [
            part
            for record in records
            for segment in record.segments
            for part in (parts_by_path[segment.part_path],)
        ]
        if [part.part_number for part in part_order] != list(range(1, len(part_order) + 1)):
            raise ObjectBackupError(
                "BACKUP_OBJECT_INVENTORY_PART_MISMATCH",
                "portable parts are not ordered by inventory object and segment",
            )
        for record in records:
            object_digest = hashlib.sha256()
            object_bytes = 0
            for segment in record.segments:
                part = parts_by_path[segment.part_path]
                if (
                    part.member_name != segment.member_name
                    or part.source_offset != segment.source_offset
                    or part.source_size_bytes != segment.size_bytes
                    or part.source_sha256 != segment.sha256
                    or part.size_bytes != segment.part_size_bytes
                    or part.sha256 != segment.part_sha256
                ):
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_INVENTORY_PART_MISMATCH",
                        "a portable part receipt differs from its inventory segment",
                    )
                segment_size, segment_sha = self._verify_part_payload(
                    part,
                    decryptor,
                    object_digest=object_digest,
                )
                if segment_size != segment.size_bytes or segment_sha != segment.sha256:
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_PART_CONTENT_MISMATCH",
                        "a decrypted portable part differs from its source segment",
                    )
                object_bytes += segment_size
            if object_bytes != record.size_bytes or object_digest.hexdigest() != record.sha256:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_CONTENT_HASH_MISMATCH",
                    "portable parts do not reconstruct the inventory object hash",
                )
        return ObjectBackupVerificationReport(
            mode="portable",
            consistency_coordinate=artifact.inventory.consistency_coordinate,
            object_count=len(records),
            total_bytes=sum(record.size_bytes for record in records),
            verified_part_count=len(artifact.parts),
            content_sha256=_records_content_sha256(records),
        )

    @staticmethod
    def _verify_inventory_file(inventory: ObjectInventoryArtifact) -> None:
        try:
            info = inventory.path.stat()
        except FileNotFoundError as exc:
            raise ObjectBackupError(
                "BACKUP_OBJECT_INVENTORY_MISSING", "the object inventory artifact is missing"
            ) from exc
        if (
            inventory.path.is_symlink()
            or not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ObjectBackupError(
                "BACKUP_OBJECT_INVENTORY_INVALID", "the object inventory path is unsafe"
            )
        size, digest = _sha256_file(inventory.path)
        if size != inventory.size_bytes or digest != inventory.sha256:
            raise ObjectBackupError(
                "BACKUP_OBJECT_INVENTORY_HASH_MISMATCH",
                "the object inventory does not match its receipt hash",
            )

    def _read_inventory(
        self,
        inventory: ObjectInventoryArtifact,
        *,
        decryptor: AgeDecryptedReader | None,
        expected_bucket_reference: str | None = None,
        expected_prefix: str | None = None,
    ) -> tuple[ObjectInventoryRecord, ...]:
        return self._read_inventory_document(
            inventory,
            decryptor=decryptor,
            expected_bucket_reference=expected_bucket_reference,
            expected_prefix=expected_prefix,
        )[1]

    def _read_inventory_document(
        self,
        inventory: ObjectInventoryArtifact,
        *,
        decryptor: AgeDecryptedReader | None,
        expected_bucket_reference: str | None = None,
        expected_prefix: str | None = None,
    ) -> tuple[ObjectInventoryHeader, tuple[ObjectInventoryRecord, ...]]:
        with self._decompressed_reader(inventory, decryptor=decryptor) as stream:
            header_line = stream.readline(_MAX_INVENTORY_LINE_BYTES + 1)
            if not header_line or len(header_line) > _MAX_INVENTORY_LINE_BYTES:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_INVENTORY_INVALID",
                    "the object inventory header is absent or oversized",
                )
            try:
                header = ObjectInventoryHeader.model_validate(_load_json_strict(header_line))
            except ObjectBackupError:
                raise
            except Exception as exc:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_INVENTORY_INVALID",
                    "the object inventory header violates its strict contract",
                ) from exc
            records: list[ObjectInventoryRecord] = []
            while line := stream.readline(_MAX_INVENTORY_LINE_BYTES + 1):
                if len(line) > _MAX_INVENTORY_LINE_BYTES:
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_INVENTORY_INVALID",
                        "an object inventory record is oversized",
                    )
                try:
                    record = ObjectInventoryRecord.model_validate(_load_json_strict(line))
                except ObjectBackupError:
                    raise
                except Exception as exc:
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_INVENTORY_INVALID",
                        "an object inventory record violates its strict contract",
                    ) from exc
                records.append(record)
                if len(records) > _MAX_OBJECT_COUNT:
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_INVENTORY_TOO_LARGE",
                        "the object inventory exceeds its bounded record count",
                    )
        if [record.ordinal for record in records] != list(range(len(records))):
            raise ObjectBackupError(
                "BACKUP_OBJECT_INVENTORY_INVALID",
                "object inventory ordinals must be contiguous",
            )
        keys = [record.object_key for record in records]
        if keys != sorted(keys) or len(keys) != len(set(keys)):
            raise ObjectBackupError(
                "BACKUP_OBJECT_INVENTORY_INVALID",
                "object inventory keys must be sorted and unique",
            )
        if (
            header.mode != inventory.mode
            or header.consistency_coordinate != inventory.consistency_coordinate
            or header.object_count != inventory.object_count
            or header.total_bytes != inventory.total_bytes
            or header.object_count != len(records)
            or header.total_bytes != sum(record.size_bytes for record in records)
            or _coordinate(records) != header.consistency_coordinate
            or (
                expected_bucket_reference is not None
                and header.bucket_reference != expected_bucket_reference
            )
            or (expected_prefix is not None and header.prefix != expected_prefix)
        ):
            raise ObjectBackupError(
                "BACKUP_OBJECT_INVENTORY_SUMMARY_MISMATCH",
                "the object inventory header differs from its exact records or receipt",
            )
        return header, tuple(records)

    @contextmanager
    def _decompressed_reader(
        self,
        inventory: ObjectInventoryArtifact,
        *,
        decryptor: AgeDecryptedReader | None,
    ) -> Iterator[BinaryIO]:
        try:
            import zstandard
        except ImportError as exc:  # pragma: no cover - packaging contract
            raise ObjectBackupError(
                "BACKUP_OBJECT_ZSTD_UNAVAILABLE", "the zstd runtime dependency is absent"
            ) from exc
        if inventory.mode == "portable":
            if decryptor is None:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_AGE_IDENTITY_REQUIRED",
                    "portable verification requires an age identity",
                )
            source_context = decryptor.open(inventory.path, cwd=inventory.path.parent)
        else:
            source_context = _binary_file_reader(inventory.path)
        try:
            with (
                source_context as source,
                zstandard.ZstdDecompressor().stream_reader(source, closefd=False) as decompressed,
            ):
                buffered = io.BufferedReader(decompressed)
                try:
                    yield cast(BinaryIO, buffered)
                    while buffered.read(_STREAM_CHUNK_BYTES):
                        pass
                finally:
                    buffered.close()
        except ObjectBackupError:
            raise
        except Exception as exc:
            raise ObjectBackupError(
                "BACKUP_OBJECT_INVENTORY_INVALID",
                "the object inventory could not be decrypted or decompressed",
            ) from exc

    def _verify_part_payload(
        self,
        part: PortableObjectPartArtifact,
        decryptor: AgeDecryptedReader,
        *,
        object_digest: Any,
    ) -> tuple[int, str]:
        digest = hashlib.sha256()
        size = 0
        with self._part_payload_reader(part, decryptor) as payload:
            while chunk := payload.read(_STREAM_CHUNK_BYTES):
                digest.update(chunk)
                object_digest.update(chunk)
                size += len(chunk)
        return size, digest.hexdigest()

    @contextmanager
    def _part_payload_reader(
        self,
        part: PortableObjectPartArtifact,
        decryptor: AgeDecryptedReader,
    ) -> Iterator[BinaryIO]:
        try:
            import zstandard
        except ImportError as exc:  # pragma: no cover - packaging contract
            raise ObjectBackupError(
                "BACKUP_OBJECT_ZSTD_UNAVAILABLE", "the zstd runtime dependency is absent"
            ) from exc
        try:
            with (
                decryptor.open(part.path, cwd=part.path.parent) as encrypted,
                zstandard.ZstdDecompressor().stream_reader(
                    encrypted, closefd=False
                ) as decompressed,
                tarfile.open(fileobj=decompressed, mode="r|") as archive,
            ):
                member = archive.next()
                if (
                    member is None
                    or not member.isfile()
                    or member.name != part.member_name
                    or member.size != part.source_size_bytes
                    or member.uid != 0
                    or member.gid != 0
                    or stat.S_IMODE(member.mode) != 0o600
                    or member.mtime != 0
                ):
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_PART_FORMAT_INVALID",
                        "a portable part tar member violates its strict contract",
                    )
                payload = archive.extractfile(member)
                if payload is None:
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_PART_FORMAT_INVALID",
                        "a portable part tar member has no payload",
                    )
                yield cast(BinaryIO, payload)
                while payload.read(_STREAM_CHUNK_BYTES):
                    pass
                if archive.next() is not None:
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_PART_FORMAT_INVALID",
                        "a portable part must contain exactly one tar member",
                    )
                while decompressed.read(_STREAM_CHUNK_BYTES):
                    pass
        except ObjectBackupError:
            raise
        except Exception as exc:
            raise ObjectBackupError(
                "BACKUP_OBJECT_PART_FORMAT_INVALID",
                "a portable part could not be decrypted or decompressed",
            ) from exc
