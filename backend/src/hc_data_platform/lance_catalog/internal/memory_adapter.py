"""Deterministic in-memory catalog repository and writer lock for tests."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Lock, RLock

from ..models import (
    DatasetSchemaSnapshot,
    DatasetVersionRef,
    PendingReconciliation,
    RolloutLineage,
    StorageCommitReceipt,
)
from ..service import (
    CatalogConflictError,
    DatasetReconciliationRequired,
    SchemaIncompatibleError,
)


class InMemoryCatalogRepository:
    """Transactional catalog fake used with the real Lance adapter in tests."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._schemas: dict[tuple[str, str], DatasetSchemaSnapshot] = {}
        self._dataset_uris: dict[tuple[str, str], str] = {}
        self._receipts: dict[str, StorageCommitReceipt] = {}
        self._versions: dict[tuple[str, str], dict[int, StorageCommitReceipt]] = {}
        self._idempotency: dict[tuple[str, str, str, str, str], StorageCommitReceipt] = {}
        self._pending: dict[str, PendingReconciliation] = {}

    def register_schema(self, snapshot: DatasetSchemaSnapshot, dataset_uri: str) -> None:
        key = snapshot.project_id, snapshot.dataset_id
        with self._lock:
            existing = self._schemas.get(key)
            if existing is not None and (
                existing != snapshot or self._dataset_uris[key] != dataset_uri
            ):
                raise SchemaIncompatibleError(
                    f"dataset {key!r} already has a different schema or URI"
                )
            self._schemas[key] = snapshot
            self._dataset_uris[key] = dataset_uri

    def schema_for(self, project_id: str, dataset_id: str) -> DatasetSchemaSnapshot | None:
        with self._lock:
            return self._schemas.get((project_id, dataset_id))

    def find_idempotent(
        self,
        project_id: str,
        dataset_id: str,
        idempotency_key: tuple[str, str, str],
    ) -> StorageCommitReceipt | None:
        with self._lock:
            return self._idempotency.get((project_id, dataset_id, *idempotency_key))

    def has_storage_commit(self, storage_commit_id: str) -> bool:
        with self._lock:
            return storage_commit_id in self._receipts

    def record_commit(self, receipt: StorageCommitReceipt) -> None:
        manifest = receipt.manifest
        key = manifest.project_id, manifest.dataset_id
        idempotency = *key, *manifest.idempotency_key
        with self._lock:
            existing_receipt = self._receipts.get(receipt.storage_commit_id)
            if existing_receipt is not None:
                if existing_receipt != receipt:
                    raise CatalogConflictError("storage commit receipt changed")
                return
            existing_idempotency = self._idempotency.get(idempotency)
            if existing_idempotency is not None:
                if existing_idempotency.storage_commit_id != receipt.storage_commit_id:
                    raise CatalogConflictError("idempotency key already has another commit")
                return
            versions = self._versions.setdefault(key, {})
            expected = max(versions, default=0) + 1
            if receipt.version_ref.version != expected:
                raise DatasetReconciliationRequired(
                    f"cannot index version {receipt.version_ref.version}; expected {expected}"
                )
            versions[receipt.version_ref.version] = receipt
            self._receipts[receipt.storage_commit_id] = receipt
            self._idempotency[idempotency] = receipt
            self._pending.pop(receipt.storage_commit_id, None)

    def record_pending(self, pending: PendingReconciliation) -> None:
        with self._lock:
            self._pending[pending.storage_commit_id] = pending

    def pending_reconciliations(self) -> tuple[PendingReconciliation, ...]:
        with self._lock:
            return tuple(self._pending.values())

    def list_versions(self, project_id: str, dataset_id: str) -> tuple[DatasetVersionRef, ...]:
        with self._lock:
            versions = self._versions.get((project_id, dataset_id), {})
            return tuple(versions[number].version_ref for number in sorted(versions))

    def lineage(
        self, project_id: str, dataset_id: str, rollout_id: str, version: int
    ) -> RolloutLineage:
        with self._lock:
            versions = self._versions.get((project_id, dataset_id), {})
            candidates = [
                receipt
                for number, receipt in versions.items()
                if number <= version and receipt.manifest.rollout_id == rollout_id
            ]
            if not candidates:
                raise KeyError((project_id, dataset_id, version, rollout_id))
            receipt = max(candidates, key=lambda item: item.version_ref.version)
            manifest = receipt.manifest
            selected_version = versions[version].version_ref
            return RolloutLineage(
                project_id=project_id,
                dataset_id=dataset_id,
                dataset_version=version,
                rollout_id=rollout_id,
                source_sha256=manifest.source_sha256,
                converter_version=manifest.converter_version,
                schema_snapshot_id=manifest.schema_snapshot_id,
                schema_fingerprint=manifest.schema_fingerprint,
                fragment_uri=manifest.fragment_uri,
                fragment_content_hash=manifest.content_hash,
                dataset_uri=selected_version.dataset_uri,
                lance_version=selected_version.lance_version,
            )


class InMemoryDatasetWriterLock:
    """Per-project/dataset lock fake with the same lifetime as the advisory lock."""

    def __init__(self) -> None:
        self._guard = Lock()
        self._locks: dict[tuple[str, str], RLock] = {}

    @contextmanager
    def acquire(self, project_id: str, dataset_id: str) -> Iterator[None]:
        key = project_id, dataset_id
        with self._guard:
            lock = self._locks.setdefault(key, RLock())
        with lock:
            yield
