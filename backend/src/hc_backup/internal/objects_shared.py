"""Internal checkpoint records, filesystem helpers, and JSON codecs for object backups."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Literal

from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator

from hc_backup.contracts import ArtifactPath, Sha256, canonical_json_bytes

from .io_helpers import fsync_directory, sha256_file
from .objects_contracts import (
    _STREAM_CHUNK_BYTES,
    ObjectBackupError,
    ObjectInventoryRecord,
    PortableObjectPartArtifact,
    _StrictModel,
)


class _ListedObject(_StrictModel):
    object_key: str
    version_id: str
    etag: str
    size_bytes: int = Field(ge=0)
    last_modified: AwareDatetime

    @field_validator("object_key")
    @classmethod
    def validate_key(cls, value: str) -> str:
        return ObjectInventoryRecord.require_s3_key(value)

    @field_validator("version_id")
    @classmethod
    def validate_version(cls, value: str) -> str:
        return ObjectInventoryRecord.require_version_id(value)

    @field_validator("etag")
    @classmethod
    def validate_etag(cls, value: str) -> str:
        return ObjectInventoryRecord.require_etag(value)

    @field_validator("last_modified")
    @classmethod
    def validate_timestamp(cls, value: datetime) -> datetime:
        return ObjectInventoryRecord.require_utc(value)


class _PartPlan(_StrictModel):
    part_number: int = Field(gt=0)
    object_ordinal: int = Field(ge=0)
    segment_number: int = Field(ge=0)
    logical_path: ArtifactPath
    member_name: str
    source_offset: int = Field(ge=0)
    source_size_bytes: int = Field(ge=0)


class _CheckpointRecord(_StrictModel):
    object_key: str
    version_id: str
    etag: str
    size_bytes: int = Field(ge=0)
    sha256: Sha256
    last_modified: AwareDatetime


class _PortableCheckpoint(_StrictModel):
    format_version: Literal["hc-object-portable-checkpoint/v1"] = "hc-object-portable-checkpoint/v1"
    consistency_coordinate: str
    age_recipient_sha256: Sha256
    max_part_bytes: int
    inventory_logical_path: ArtifactPath
    records: tuple[_CheckpointRecord, ...]
    plans: tuple[_PartPlan, ...]
    completed_parts: tuple[PortableObjectPartArtifact, ...] = ()

    @model_validator(mode="after")
    def require_sorted_checkpoint(self) -> _PortableCheckpoint:
        if [plan.part_number for plan in self.plans] != list(range(1, len(self.plans) + 1)):
            raise ValueError("checkpoint part plan is not contiguous")
        completed = [part.part_number for part in self.completed_parts]
        if completed != sorted(completed) or len(completed) != len(set(completed)):
            raise ValueError("checkpoint completed parts are not sorted and unique")
        return self


def _sha256_file(path: Path) -> tuple[int, str]:
    return sha256_file(path, chunk_bytes=_STREAM_CHUNK_BYTES)


def _fsync_directory(path: Path) -> None:
    fsync_directory(path)


def _secure_staging(directory: Path) -> Path:
    resolved = directory.resolve(strict=True)
    info = resolved.stat()
    if (
        directory.is_symlink()
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise ObjectBackupError(
            "BACKUP_OBJECT_STAGING_UNSAFE",
            "the object-backup staging directory must be owner-only",
        )
    return resolved


def _private_directory(parent: Path, name: str) -> Path:
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        raise ObjectBackupError(
            "BACKUP_OBJECT_PATH_INVALID", "an object artifact directory name is invalid"
        )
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
        raise ObjectBackupError(
            "BACKUP_OBJECT_STAGING_UNSAFE", "an object artifact directory is unsafe"
        )
    return resolved


def _load_json_strict(payload: bytes) -> object:
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                raise ObjectBackupError(
                    "BACKUP_OBJECT_INVENTORY_INVALID",
                    "object backup JSON contains duplicate member names",
                )
            result[key] = value
        return result

    try:
        return json.loads(payload, object_pairs_hook=pairs)
    except ObjectBackupError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ObjectBackupError(
            "BACKUP_OBJECT_INVENTORY_INVALID", "object backup JSON is malformed"
        ) from exc


def _atomic_json(path: Path, model: BaseModel) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.partial")
    if temporary.exists() or temporary.is_symlink():
        raise ObjectBackupError(
            "BACKUP_OBJECT_STAGING_CONFLICT", "an object backup partial file already exists"
        )
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(canonical_json_bytes(model.model_dump(mode="json")))
            stream.write(b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        _fsync_directory(path.parent)
    except BaseException:
        with suppress(FileNotFoundError):
            temporary.unlink()
        raise


def _coordinate(records: Sequence[ObjectInventoryRecord]) -> str:
    evidence = [
        {
            "etag": record.etag,
            "last_modified": record.last_modified.isoformat(),
            "object_key": record.object_key,
            "sha256": record.sha256,
            "size_bytes": record.size_bytes,
            "version_id": record.version_id,
        }
        for record in records
    ]
    return f"s3-version-set/v1:sha256:{hashlib.sha256(canonical_json_bytes(evidence)).hexdigest()}"


def _records_content_sha256(records: Sequence[ObjectInventoryRecord]) -> str:
    evidence = [
        {
            "object_key": record.object_key,
            "sha256": record.sha256,
            "size_bytes": record.size_bytes,
            "version_id": record.version_id,
        }
        for record in records
    ]
    return hashlib.sha256(canonical_json_bytes(evidence)).hexdigest()


class _HashingVersionBody:
    def __init__(self, body: Any, *, expected_bytes: int) -> None:
        self._body = body
        self._expected = expected_bytes
        self._digest = hashlib.sha256()
        self.bytes_read = 0

    @property
    def sha256(self) -> str:
        return self._digest.hexdigest()

    def read(self, size: int = -1) -> bytes:
        chunk = self._body.read(size)
        if not isinstance(chunk, bytes):
            raise ObjectBackupError(
                "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                "an object-version body returned non-byte content",
            )
        self.bytes_read += len(chunk)
        if self.bytes_read > self._expected:
            raise ObjectBackupError(
                "BACKUP_OBJECT_SOURCE_RESPONSE_INVALID",
                "an object-version body exceeded its declared size",
            )
        self._digest.update(chunk)
        return chunk

    def close(self) -> None:
        close = getattr(self._body, "close", None)
        if callable(close):
            close()


@contextmanager
def _private_file_writer(path: Path) -> Iterator[BinaryIO]:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb", buffering=0) as stream:
        yield stream
        stream.flush()
        os.fsync(stream.fileno())


def _sha_text(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _restore_not_found(error: BaseException) -> bool:
    response = getattr(error, "response", None)
    if not isinstance(response, Mapping):
        return isinstance(error, (FileNotFoundError, KeyError))
    details = response.get("Error")
    return isinstance(details, Mapping) and str(details.get("Code")) in {
        "404",
        "NoSuchKey",
        "NotFound",
    }


@contextmanager
def _binary_file_reader(path: Path) -> Iterator[BinaryIO]:
    with path.open("rb") as stream:
        yield stream
