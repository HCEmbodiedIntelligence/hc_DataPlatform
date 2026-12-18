"""Core object backup schemas, error contracts, and age/S3 protocols."""

from __future__ import annotations

import re
from collections.abc import Mapping
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, BinaryIO, Literal, Protocol

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from hc_backup.contracts import ArtifactPath, Sha256

SafeIdentifier = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9_.:-]{0,126}[A-Za-z0-9])?$",
    ),
]
AgeRecipient = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=62,
        max_length=62,
        pattern=r"^age1[023456789acdefghjklmnpqrstuvwxyz]{58}$",
    ),
]

_ETAG = re.compile(r'^[^\x00\r\n"]{1,255}$')
_VERSION_ID = re.compile(r"^[^\x00\r\n]{1,1024}$")
_AGE_VERSION = re.compile(r"^v?(?P<version>[0-9]+\.[0-9]+\.[0-9]+)(?:\s|$)")
_CHECKPOINT_NAME = ".hc-object-portable-checkpoint.json"
_PART_OUTPUT_OVERHEAD_BYTES = 128 * 1024
_STREAM_CHUNK_BYTES = 1024 * 1024
_MAX_INVENTORY_LINE_BYTES = 4 * 1024 * 1024
_MAX_OBJECT_COUNT = 10_000_000
_MAX_LIST_PAGES = 10_000


def _normalize_etag(value: str) -> str:
    if value.startswith('"') or value.endswith('"'):
        if len(value) < 3 or not (value.startswith('"') and value.endswith('"')):
            raise ValueError("object ETag quoting is invalid")
        value = value[1:-1]
    if _ETAG.fullmatch(value) is None:
        raise ValueError("object ETag is invalid")
    return value


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ObjectBackupError(RuntimeError):
    """Stable, redacted object-backup failure."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class PortableObjectSegment(_StrictModel):
    part_path: ArtifactPath
    part_size_bytes: int = Field(gt=0)
    part_sha256: Sha256
    member_name: str = Field(pattern=r"^segments/object-[0-9]{8}-segment-[0-9]{8}\.bin$")
    source_offset: int = Field(ge=0)
    size_bytes: int = Field(ge=0)
    sha256: Sha256


class ObjectInventoryRecord(_StrictModel):
    kind: Literal["object"] = "object"
    ordinal: int = Field(ge=0)
    object_key: str = Field(min_length=1, max_length=1024)
    version_id: str = Field(min_length=1, max_length=1024)
    etag: str = Field(min_length=1, max_length=255)
    size_bytes: int = Field(ge=0)
    sha256: Sha256
    last_modified: AwareDatetime
    segments: tuple[PortableObjectSegment, ...] = ()

    @field_validator("object_key")
    @classmethod
    def require_s3_key(cls, value: str) -> str:
        if "\x00" in value or "\r" in value or "\n" in value:
            raise ValueError("S3 object key contains forbidden characters")
        if len(value.encode("utf-8")) > 1024:
            raise ValueError("S3 object key exceeds the provider byte limit")
        return value

    @field_validator("version_id")
    @classmethod
    def require_version_id(cls, value: str) -> str:
        if value == "null" or _VERSION_ID.fullmatch(value) is None:
            raise ValueError("an immutable non-null object VersionId is required")
        return value

    @field_validator("etag")
    @classmethod
    def require_etag(cls, value: str) -> str:
        return _normalize_etag(value)

    @field_validator("last_modified")
    @classmethod
    def require_utc(cls, value: datetime) -> datetime:
        if value.utcoffset() != timezone.utc.utcoffset(value):
            raise ValueError("object last-modified timestamp must be UTC")
        return value

    @model_validator(mode="after")
    def require_contiguous_segments(self) -> ObjectInventoryRecord:
        if not self.segments:
            return self
        offset = 0
        paths: set[str] = set()
        for segment in self.segments:
            if segment.source_offset != offset:
                raise ValueError("portable object segments must be contiguous")
            if segment.part_path in paths:
                raise ValueError("portable part paths must be unique")
            paths.add(segment.part_path)
            offset += segment.size_bytes
        if offset != self.size_bytes:
            raise ValueError("portable object segments do not cover the source object")
        return self


class ObjectInventoryHeader(_StrictModel):
    format_version: Literal["hc-object-inventory/v1"] = "hc-object-inventory/v1"
    kind: Literal["header"] = "header"
    mode: Literal["snapshot", "portable"]
    provider: Literal["s3_compatible", "aws_s3", "aliyun_oss"]
    bucket_reference: str = Field(min_length=1, max_length=255)
    prefix: str = Field(max_length=512)
    versioning_status: Literal["enabled"] = "enabled"
    consistency_coordinate: str = Field(pattern=r"^s3-version-set/v1:sha256:[0-9a-f]{64}$")
    object_count: int = Field(ge=0, le=_MAX_OBJECT_COUNT)
    total_bytes: int = Field(ge=0)
    max_part_bytes: int | None = Field(default=None, ge=256 * 1024)
    age_recipient_sha256: Sha256 | None = None

    @model_validator(mode="after")
    def require_mode_fields(self) -> ObjectInventoryHeader:
        if self.mode == "portable":
            if self.max_part_bytes is None or self.age_recipient_sha256 is None:
                raise ValueError("portable inventory requires part and recipient metadata")
        elif self.max_part_bytes is not None or self.age_recipient_sha256 is not None:
            raise ValueError("snapshot inventory cannot contain portable metadata")
        return self


class ObjectInventoryArtifact(_StrictModel):
    path: Path
    logical_path: ArtifactPath
    mode: Literal["snapshot", "portable"]
    media_type: Literal[
        "application/vnd.hc.object-inventory.v1+jsonl+zstd",
        "application/vnd.hc.object-inventory.v1+jsonl+zstd+age",
    ]
    client_side_encryption: Literal["repository_kms_only", "age_x25519_v1"]
    size_bytes: int = Field(gt=0)
    sha256: Sha256
    consistency_coordinate: str = Field(pattern=r"^s3-version-set/v1:sha256:[0-9a-f]{64}$")
    object_count: int = Field(ge=0, le=_MAX_OBJECT_COUNT)
    total_bytes: int = Field(ge=0)

    @model_validator(mode="after")
    def require_encryption_for_mode(self) -> ObjectInventoryArtifact:
        if self.mode == "portable":
            expected_media = "application/vnd.hc.object-inventory.v1+jsonl+zstd+age"
            expected_encryption = "age_x25519_v1"
        else:
            expected_media = "application/vnd.hc.object-inventory.v1+jsonl+zstd"
            expected_encryption = "repository_kms_only"
        if self.media_type != expected_media or self.client_side_encryption != expected_encryption:
            raise ValueError("inventory media type and encryption do not match its mode")
        return self


class PortableObjectPartArtifact(_StrictModel):
    path: Path
    logical_path: ArtifactPath
    part_number: int = Field(gt=0)
    object_ordinal: int = Field(ge=0)
    segment_number: int = Field(ge=0)
    member_name: str = Field(pattern=r"^segments/object-[0-9]{8}-segment-[0-9]{8}\.bin$")
    source_offset: int = Field(ge=0)
    source_size_bytes: int = Field(ge=0)
    source_sha256: Sha256
    size_bytes: int = Field(gt=0)
    sha256: Sha256
    media_type: Literal["application/vnd.hc.object-part.v1+tar+zstd+age"] = (
        "application/vnd.hc.object-part.v1+tar+zstd+age"
    )
    client_side_encryption: Literal["age_x25519_v1"] = "age_x25519_v1"


class ObjectBackupArtifact(_StrictModel):
    format_version: Literal["hc-object-backup-artifact/v1"] = "hc-object-backup-artifact/v1"
    inventory: ObjectInventoryArtifact
    parts: tuple[PortableObjectPartArtifact, ...] = ()
    resumed_part_count: int = Field(ge=0)
    max_part_bytes: int | None = Field(default=None, ge=256 * 1024)
    age_recipient_sha256: Sha256 | None = None

    @model_validator(mode="after")
    def require_consistent_parts(self) -> ObjectBackupArtifact:
        numbers = [part.part_number for part in self.parts]
        paths = [part.logical_path for part in self.parts]
        if numbers != list(range(1, len(numbers) + 1)):
            raise ValueError("portable part numbers must be contiguous")
        if len(paths) != len(set(paths)):
            raise ValueError("portable part paths must be unique")
        if self.inventory.mode == "portable":
            if self.max_part_bytes is None or self.age_recipient_sha256 is None:
                raise ValueError("portable backup summary is incomplete")
            if any(part.size_bytes > self.max_part_bytes for part in self.parts):
                raise ValueError("portable part exceeds the configured upper bound")
        elif self.parts or self.max_part_bytes is not None or self.age_recipient_sha256 is not None:
            raise ValueError("snapshot backup cannot contain portable parts")
        if self.resumed_part_count > len(self.parts):
            raise ValueError("resumed part count exceeds the artifact part count")
        return self


class ObjectBackupVerificationReport(_StrictModel):
    mode: Literal["snapshot", "portable"]
    consistency_coordinate: str = Field(pattern=r"^s3-version-set/v1:sha256:[0-9a-f]{64}$")
    object_count: int = Field(ge=0)
    total_bytes: int = Field(ge=0)
    verified_part_count: int = Field(ge=0)
    content_sha256: Sha256


class ObjectRestoreReport(_StrictModel):
    target_bucket_reference: str = Field(min_length=1, max_length=255)
    target_prefix: str = Field(min_length=1, max_length=512)
    object_count: int = Field(ge=0)
    total_bytes: int = Field(ge=0)
    resumed_object_count: int = Field(ge=0)
    source_content_sha256: Sha256
    target_version_set_sha256: Sha256


class S3VersionClient(Protocol):
    def get_bucket_versioning(self, **kwargs: object) -> Mapping[str, Any]: ...

    def list_object_versions(self, **kwargs: object) -> Mapping[str, Any]: ...

    def list_multipart_uploads(self, **kwargs: object) -> Mapping[str, Any]: ...

    def get_object(self, **kwargs: object) -> Mapping[str, Any]: ...


class S3ObjectRestoreClient(Protocol):
    def get_bucket_versioning(self, **kwargs: object) -> Mapping[str, Any]: ...

    def head_object(self, **kwargs: object) -> Mapping[str, Any]: ...

    def get_object(self, **kwargs: object) -> Mapping[str, Any]: ...

    def put_object(self, **kwargs: object) -> Mapping[str, Any]: ...


class AgeEncryptedWriter(Protocol):
    def open(self, destination: Path, *, cwd: Path) -> AbstractContextManager[BinaryIO]: ...


class AgeDecryptedReader(Protocol):
    def open(self, source: Path, *, cwd: Path) -> AbstractContextManager[BinaryIO]: ...


class AgeToolchain(_StrictModel):
    age: tuple[str, ...] = ("age",)
    required_version: str = Field(default="1.3.1", pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")

    @field_validator("age")
    @classmethod
    def require_argv_prefix(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or len(value) > 32:
            raise ValueError("age argv prefix must contain 1..32 arguments")
        if any(not item or any(char in item for char in ("\x00", "\r", "\n")) for item in value):
            raise ValueError("age argv prefix contains invalid text")
        return value
