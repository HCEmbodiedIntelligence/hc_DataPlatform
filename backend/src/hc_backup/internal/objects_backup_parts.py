"""Resumable tar/zstd/age part-writing and inventory emission mixin."""

from __future__ import annotations

import os
import stat
import tarfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Lock
from typing import BinaryIO, cast

from hc_backup.contracts import canonical_json_bytes

from .objects_contracts import (
    _MAX_INVENTORY_LINE_BYTES,
    _PART_OUTPUT_OVERHEAD_BYTES,
    AgeEncryptedWriter,
    AgeToolchain,
    ObjectBackupError,
    ObjectInventoryHeader,
    ObjectInventoryRecord,
    PortableObjectPartArtifact,
    PortableObjectSegment,
    S3VersionClient,
    _normalize_etag,
)
from .objects_shared import (
    _atomic_json,
    _fsync_directory,
    _HashingVersionBody,
    _ListedObject,
    _load_json_strict,
    _PartPlan,
    _PortableCheckpoint,
    _private_directory,
    _private_file_writer,
    _sha256_file,
)


class _S3ObjectBackupPartsMixin:
    _client: S3VersionClient
    _bucket: str
    _prefix: str
    _age_toolchain: AgeToolchain
    _max_part_bytes: int
    _max_workers: int
    _read_chunk_bytes: int
    _retry_attempts: int
    _sleep: Callable[[float], None]
    _list_lock: Lock

    @staticmethod
    def _inventory_logical_path(name: str, *, portable: bool) -> str:
        expected_suffix = ".jsonl.zst.age" if portable else ".jsonl.zst"
        if (
            not name.endswith(expected_suffix)
            or len(name) > 128
            or name in {".", ".."}
            or "/" in name
            or "\\" in name
        ):
            raise ObjectBackupError(
                "BACKUP_OBJECT_PATH_INVALID", "the object inventory filename is invalid"
            )
        return f"objects/{name}"

    @staticmethod
    def _artifact_destination(staging: Path, logical_path: str) -> Path:
        parts = logical_path.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise ObjectBackupError(
                "BACKUP_OBJECT_PATH_INVALID", "an object artifact path is invalid"
            )
        parent = staging
        for name in parts[:-1]:
            parent = _private_directory(parent, name)
        destination = parent / parts[-1]
        try:
            resolved_parent = destination.parent.resolve(strict=True)
        except OSError as exc:
            raise ObjectBackupError(
                "BACKUP_OBJECT_STAGING_UNSAFE", "an object artifact parent is unavailable"
            ) from exc
        if resolved_parent != parent.resolve(strict=True):
            raise ObjectBackupError(
                "BACKUP_OBJECT_STAGING_UNSAFE", "an object artifact parent is unsafe"
            )
        return destination

    @staticmethod
    def _reject_existing(path: Path) -> None:
        if path.exists() or path.is_symlink():
            raise ObjectBackupError(
                "BACKUP_OBJECT_ARTIFACT_EXISTS", "an object backup artifact already exists"
            )

    @staticmethod
    def _part_plans(
        records: Sequence[ObjectInventoryRecord], *, max_part_bytes: int
    ) -> tuple[_PartPlan, ...]:
        payload_bytes = max_part_bytes - _PART_OUTPUT_OVERHEAD_BYTES
        plans: list[_PartPlan] = []
        next_part = 1
        for record in records:
            offsets = range(0, record.size_bytes, payload_bytes) if record.size_bytes else (0,)
            for segment_number, offset in enumerate(offsets):
                size = min(payload_bytes, record.size_bytes - offset)
                plans.append(
                    _PartPlan(
                        part_number=next_part,
                        object_ordinal=record.ordinal,
                        segment_number=segment_number,
                        logical_path=f"objects/parts/part-{next_part:08d}.tar.zst.age",
                        member_name=(
                            f"segments/object-{record.ordinal:08d}-segment-{segment_number:08d}.bin"
                        ),
                        source_offset=offset,
                        source_size_bytes=size,
                    )
                )
                next_part += 1
        return tuple(plans)

    def _load_or_create_checkpoint(
        self, path: Path, expected: _PortableCheckpoint
    ) -> _PortableCheckpoint:
        if not path.exists():
            _atomic_json(path, expected)
            return expected
        info = path.stat()
        if (
            path.is_symlink()
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_size > 64 * 1024 * 1024
        ):
            raise ObjectBackupError(
                "BACKUP_OBJECT_CHECKPOINT_INVALID",
                "the portable checkpoint file is unsafe",
            )
        document = _load_json_strict(path.read_bytes())
        try:
            loaded = _PortableCheckpoint.model_validate(document)
        except Exception as exc:
            raise ObjectBackupError(
                "BACKUP_OBJECT_CHECKPOINT_INVALID",
                "the portable checkpoint does not match its strict contract",
            ) from exc
        if loaded.model_copy(update={"completed_parts": ()}) != expected:
            raise ObjectBackupError(
                "BACKUP_OBJECT_RESUME_SOURCE_MISMATCH",
                "the portable checkpoint belongs to a different version set or recipient",
            )
        plans = {plan.part_number: plan for plan in loaded.plans}
        for part in loaded.completed_parts:
            plan = plans.get(part.part_number)
            if plan is None:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_CHECKPOINT_INVALID",
                    "a checkpoint part has no matching plan",
                )
            expected_path = self._artifact_destination(path.parent, plan.logical_path)
            if (
                part.path.resolve(strict=False) != expected_path.resolve(strict=False)
                or part.logical_path != plan.logical_path
                or part.object_ordinal != plan.object_ordinal
                or part.segment_number != plan.segment_number
                or part.member_name != plan.member_name
                or part.source_offset != plan.source_offset
                or part.source_size_bytes != plan.source_size_bytes
            ):
                raise ObjectBackupError(
                    "BACKUP_OBJECT_CHECKPOINT_INVALID",
                    "a checkpoint part does not match its deterministic plan",
                )
        return loaded

    @staticmethod
    def _verify_part_file(part: PortableObjectPartArtifact, *, max_part_bytes: int) -> None:
        try:
            info = part.path.stat()
        except FileNotFoundError as exc:
            raise ObjectBackupError(
                "BACKUP_OBJECT_PART_MISSING", "a portable object part is missing"
            ) from exc
        if part.path.is_symlink() or not stat.S_ISREG(info.st_mode):
            raise ObjectBackupError(
                "BACKUP_OBJECT_PART_INVALID", "a portable object part path is unsafe"
            )
        size, digest = _sha256_file(part.path)
        if (
            size != part.size_bytes
            or digest != part.sha256
            or size > max_part_bytes
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ObjectBackupError(
                "BACKUP_OBJECT_PART_HASH_MISMATCH",
                "a portable object part does not match its checkpoint hash",
            )

    def _create_part(
        self,
        plan: _PartPlan,
        record: ObjectInventoryRecord,
        *,
        destination: Path,
        encryptor: AgeEncryptedWriter,
        max_part_bytes: int,
    ) -> PortableObjectPartArtifact:
        last_error: BaseException | None = None
        for attempt in range(self._retry_attempts):
            temporary = destination.with_name(
                f".{destination.name}.{os.getpid()}.{plan.part_number}.partial"
            )
            with suppress(FileNotFoundError):
                temporary.unlink()
            try:
                segment_digest = self._write_part_attempt(
                    plan,
                    record,
                    temporary=temporary,
                    encryptor=encryptor,
                )
                size, digest = _sha256_file(temporary)
                if size > max_part_bytes:
                    raise ObjectBackupError(
                        "BACKUP_OBJECT_PART_LIMIT_EXCEEDED",
                        "an encrypted portable part exceeds its configured upper bound",
                    )
                temporary.replace(destination)
                _fsync_directory(destination.parent)
                return PortableObjectPartArtifact(
                    path=destination,
                    logical_path=plan.logical_path,
                    part_number=plan.part_number,
                    object_ordinal=plan.object_ordinal,
                    segment_number=plan.segment_number,
                    member_name=plan.member_name,
                    source_offset=plan.source_offset,
                    source_size_bytes=plan.source_size_bytes,
                    source_sha256=segment_digest,
                    size_bytes=size,
                    sha256=digest,
                )
            except ObjectBackupError as exc:
                with suppress(FileNotFoundError):
                    temporary.unlink()
                if exc.code not in {
                    "BACKUP_OBJECT_SOURCE_READ_FAILED",
                    "BACKUP_OBJECT_PORTABLE_CREATE_FAILED",
                }:
                    raise
                last_error = exc
            except Exception as exc:
                with suppress(FileNotFoundError):
                    temporary.unlink()
                last_error = exc
            if attempt + 1 < self._retry_attempts:
                self._sleeper(min(0.1 * (2**attempt), 1.0))
        raise ObjectBackupError(
            "BACKUP_OBJECT_PORTABLE_CREATE_FAILED",
            "a portable object part exhausted bounded retries",
        ) from last_error

    def _write_part_attempt(
        self,
        plan: _PartPlan,
        record: ObjectInventoryRecord,
        *,
        temporary: Path,
        encryptor: AgeEncryptedWriter,
    ) -> str:
        try:
            import zstandard
        except ImportError as exc:  # pragma: no cover - packaging contract
            raise ObjectBackupError(
                "BACKUP_OBJECT_ZSTD_UNAVAILABLE", "the zstd runtime dependency is absent"
            ) from exc
        with self._open_version_body(
            record,
            offset=plan.source_offset,
            length=plan.source_size_bytes,
        ) as source:
            compressor = zstandard.ZstdCompressor(level=3, write_checksum=True)
            with (
                encryptor.open(temporary, cwd=temporary.parent) as encrypted,
                compressor.stream_writer(encrypted, closefd=False) as compressed,
                tarfile.open(
                    fileobj=compressed,
                    mode="w|",
                    format=tarfile.PAX_FORMAT,
                ) as archive,
            ):
                member = tarfile.TarInfo(plan.member_name)
                member.size = plan.source_size_bytes
                member.mtime = 0
                member.mode = 0o600
                member.uid = 0
                member.gid = 0
                member.uname = ""
                member.gname = ""
                archive.addfile(member, cast(BinaryIO, source))
            if source.bytes_read != plan.source_size_bytes:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                    "an exact object-version range was truncated",
                )
            return source.sha256

    @contextmanager
    def _open_version_body(
        self,
        item: _ListedObject | ObjectInventoryRecord,
        *,
        offset: int,
        length: int,
    ) -> Iterator[_HashingVersionBody]:
        request: dict[str, object] = {
            "Bucket": self._bucket,
            "Key": item.object_key,
            "VersionId": item.version_id,
        }
        if length > 0 and (offset != 0 or length != item.size_bytes):
            request["Range"] = f"bytes={offset}-{offset + length - 1}"
        try:
            response = self._client.get_object(**request)
        except Exception as exc:
            raise ObjectBackupError(
                "BACKUP_OBJECT_SOURCE_READ_FAILED",
                "an exact object version could not be opened",
            ) from exc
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
                "an exact object-version range response is malformed",
            )
        reader = _HashingVersionBody(body, expected_bytes=length)
        try:
            yield reader
            if reader.bytes_read != length:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                    "an exact object-version range was truncated",
                )
        finally:
            reader.close()

    @staticmethod
    def _attach_segments(
        records: Sequence[ObjectInventoryRecord],
        parts: Sequence[PortableObjectPartArtifact],
    ) -> tuple[ObjectInventoryRecord, ...]:
        grouped: dict[int, list[PortableObjectPartArtifact]] = {
            record.ordinal: [] for record in records
        }
        for part in parts:
            if part.object_ordinal not in grouped:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_CHECKPOINT_INVALID",
                    "a portable part references an absent inventory object",
                )
            grouped[part.object_ordinal].append(part)
        result: list[ObjectInventoryRecord] = []
        for record in records:
            object_parts = sorted(grouped[record.ordinal], key=lambda item: item.segment_number)
            segments = tuple(
                PortableObjectSegment(
                    part_path=part.logical_path,
                    part_size_bytes=part.size_bytes,
                    part_sha256=part.sha256,
                    member_name=part.member_name,
                    source_offset=part.source_offset,
                    size_bytes=part.source_size_bytes,
                    sha256=part.source_sha256,
                )
                for part in object_parts
            )
            result.append(record.model_copy(update={"segments": segments}))
        return tuple(result)

    @staticmethod
    def _write_inventory(
        destination: Path,
        *,
        header: ObjectInventoryHeader,
        records: Sequence[ObjectInventoryRecord],
        encryptor: AgeEncryptedWriter | None,
    ) -> tuple[int, str]:
        try:
            import zstandard
        except ImportError as exc:  # pragma: no cover - packaging contract
            raise ObjectBackupError(
                "BACKUP_OBJECT_ZSTD_UNAVAILABLE", "the zstd runtime dependency is absent"
            ) from exc
        temporary = destination.with_name(f".{destination.name}.{os.getpid()}.partial")
        if temporary.exists() or temporary.is_symlink():
            raise ObjectBackupError(
                "BACKUP_OBJECT_STAGING_CONFLICT", "an inventory partial file already exists"
            )
        try:
            writer_context = (
                encryptor.open(temporary, cwd=temporary.parent)
                if encryptor is not None
                else _private_file_writer(temporary)
            )
            with writer_context as output:
                compressor = zstandard.ZstdCompressor(level=3, write_checksum=True)
                with compressor.stream_writer(output, closefd=False) as compressed:
                    for model in (header, *records):
                        line = canonical_json_bytes(model.model_dump(mode="json"))
                        if len(line) > _MAX_INVENTORY_LINE_BYTES:
                            raise ObjectBackupError(
                                "BACKUP_OBJECT_INVENTORY_TOO_LARGE",
                                "an object inventory row exceeds its bounded size",
                            )
                        compressed.write(line)
                        compressed.write(b"\n")
            temporary.replace(destination)
            _fsync_directory(destination.parent)
        except BaseException:
            with suppress(FileNotFoundError):
                temporary.unlink()
            raise
        return _sha256_file(destination)
