"""Small object capabilities consumed independently of upload orchestration.

Keys are already-authorized physical locators, never inferred from ambient
upload state. Readers raise on absent objects; head returns None. Ranges use
half-open byte offsets. Streaming adapters close provider responses when the
iterator is exhausted or explicitly closed; callers close abandoned iterators.
The full ObjectStoragePort is retained for existing upload applications only.
"""

from collections.abc import Callable, Iterable, Sequence
from typing import Any, BinaryIO, Protocol, runtime_checkable

from .models import CompletedPartReference, MultipartPart, ObjectMetadata, VerifiedObject


@runtime_checkable
class ObjectHead(Protocol):
    def head(self, key: str) -> ObjectMetadata | None: ...


@runtime_checkable
class ObjectChunks(Protocol):
    def read_chunks(self, key: str, chunk_size: int = 8 * 1024 * 1024) -> Iterable[bytes]: ...


@runtime_checkable
class ObjectReader(ObjectHead, ObjectChunks, Protocol):
    """Bounded manifest and source readers need no upload or signing methods."""


@runtime_checkable
class ObjectRangeReader(Protocol):
    def read_range(self, key: str, start: int, end: int) -> bytes: ...


@runtime_checkable
class ObjectReadAuthorizer(Protocol):
    def presign_read(
        self, key: str, expires_seconds: int, *, download_name: str | None = None
    ) -> str: ...


class BrowsableObjectReader(ObjectReader, ObjectRangeReader, ObjectReadAuthorizer, Protocol):
    """Source browsers can read windows and authorize downloads, never write."""


class JsonObjectWriter(Protocol):
    def put_json(
        self, key: str, value: dict[str, Any], *, if_none_match: bool
    ) -> ObjectMetadata: ...


class JsonObjectStore(ObjectReader, JsonObjectWriter, Protocol):
    """Immutable metadata revisions need read/write JSON, not multipart uploads."""


class ObjectReferenceAuthorizer(Protocol):
    def authorize_existing_object(self, uri: str, expected_key: str) -> ObjectMetadata: ...


class MultipartObjectWriter(Protocol):
    def create_multipart(self, key: str) -> str: ...

    def presign_part(
        self, key: str, upload_id: str, part_number: int, expires_seconds: int
    ) -> str: ...

    def upload_part_stream(
        self, key: str, upload_id: str, part_number: int, body: BinaryIO, size: int
    ) -> MultipartPart: ...

    def list_parts(self, key: str, upload_id: str) -> list[MultipartPart]: ...

    def complete_multipart(
        self, key: str, upload_id: str, parts: Sequence[CompletedPartReference]
    ) -> ObjectMetadata: ...

    def abort_multipart(self, key: str, upload_id: str) -> None: ...


class ObjectDeleter(Protocol):
    def delete_object(self, key: str) -> None: ...


class ImmutableObjectWriter(Protocol):
    """Consume a caller-owned stream from its current position without closing it.

    Exact existing content is an idempotent success. Different content is never
    overwritten. Failure aborts this attempt's multipart upload; published
    objects are never deleted. Checkpoints may raise to cancel before publication.
    Progress reports cumulative transferred bytes, including reused objects.
    """

    def write_immutable(
        self,
        key: str,
        source: BinaryIO,
        *,
        size: int,
        sha256: str,
        checkpoint: Callable[[], None] | None = None,
        progress: Callable[[int], None] | None = None,
    ) -> VerifiedObject: ...


class ObjectStoragePort(
    BrowsableObjectReader,
    JsonObjectWriter,
    ObjectReferenceAuthorizer,
    MultipartObjectWriter,
    Protocol,
):
    """Compatibility aggregate for upload use cases using all capabilities.

    Read-only consumers must select a narrower capability above. Keeping this
    name stable does not require readers to implement multipart operations.
    """


@runtime_checkable
class RoutedOssBucket(Protocol):
    """Bucket adapter that selectively routes local/legacy cache and remote OSS."""

    remote: Any
    remote_only: bool

    def local_key(self, key: str) -> str | None: ...

    def legacy_metadata_if_remote_missing(self, key: str) -> Any: ...


@runtime_checkable
class ZipObjectSource(Protocol):
    """Read-only archive member source capability injected into object storage."""

    def allows(self, uri: str) -> bool: ...

    def is_member(self, key: str) -> bool: ...

    def presign_member(
        self, key: str, expires_seconds: int, download_name: str | None = None
    ) -> str: ...

    def inventory(self, uri: str, *, managed: bool = False) -> dict[str, Any] | None: ...

    def head(self, key: str) -> ObjectMetadata: ...

    def chunks(
        self,
        key: str,
        chunk_size: int,
        start: int = 0,
        end: int | None = None,
        *,
        expected_version: tuple[str, int] | None = None,
    ) -> Iterable[bytes]: ...
