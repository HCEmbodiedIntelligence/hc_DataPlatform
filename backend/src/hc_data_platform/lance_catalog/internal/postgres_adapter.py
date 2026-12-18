"""Synchronous DB-API PostgreSQL catalog adapter and advisory dataset lock."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any, Protocol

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
    _dump_json,
)


class DbApiCursor(Protocol):
    def execute(self, operation: str, parameters: Sequence[object] = ()) -> object: ...

    def fetchone(self) -> Sequence[Any] | None: ...

    def fetchall(self) -> Sequence[Sequence[Any]]: ...

    def close(self) -> None: ...


class DbApiConnection(Protocol):
    def cursor(self) -> DbApiCursor: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def close(self) -> None: ...


DbApiConnectionFactory = Callable[[], DbApiConnection]


def _snapshot_from_db(value: object) -> DatasetSchemaSnapshot:
    if isinstance(value, (str, bytes, bytearray)):
        return DatasetSchemaSnapshot.model_validate_json(value)
    return DatasetSchemaSnapshot.model_validate(value)


def _receipt_from_db(value: object) -> StorageCommitReceipt:
    if isinstance(value, (str, bytes, bytearray)):
        return StorageCommitReceipt.model_validate_json(value)
    return StorageCommitReceipt.model_validate(value)


class PostgresAdvisoryDatasetLock:
    """Session-level PostgreSQL advisory lock spanning Lance and DB commits."""

    def __init__(self, connection_factory: DbApiConnectionFactory) -> None:
        self._connection_factory = connection_factory

    @contextmanager
    def acquire(self, project_id: str, dataset_id: str) -> Iterator[None]:
        connection = self._connection_factory()
        cursor = connection.cursor()
        # PostgreSQL text parameters reject NUL separators. Canonical JSON keeps
        # the three lock components unambiguous and stable for hashtextextended().
        lock_name = _dump_json(("hc-lance-catalog", project_id, dataset_id))
        acquired = False
        try:
            cursor.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (lock_name,))
            acquired = True
            yield
        finally:
            try:
                if acquired:
                    cursor.execute(
                        "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
                        (lock_name,),
                    )
            finally:
                cursor.close()
                connection.close()


class PostgresCatalogAdapter:
    """Synchronous DB-API adapter for version, lineage, and pending records."""

    def __init__(self, connection_factory: DbApiConnectionFactory) -> None:
        self._connection_factory = connection_factory

    @contextmanager
    def _transaction(self) -> Iterator[DbApiCursor]:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            yield cursor
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def register_schema(self, snapshot: DatasetSchemaSnapshot, dataset_uri: str) -> None:
        snapshot_json = snapshot.model_dump_json()
        with self._transaction() as cursor:
            cursor.execute(
                """
                INSERT INTO lance_schema_snapshots (
                    project_id, dataset_id, schema_snapshot_id, frequency_hz,
                    fields_json, fingerprint, snapshot_json
                ) VALUES (%s, %s, %s, %s, CAST(%s AS jsonb), %s, CAST(%s AS jsonb))
                ON CONFLICT (project_id, dataset_id, schema_snapshot_id) DO NOTHING
                """,
                (
                    snapshot.project_id,
                    snapshot.dataset_id,
                    snapshot.schema_snapshot_id,
                    snapshot.frequency_hz,
                    _dump_json(snapshot.fields),
                    snapshot.fingerprint,
                    snapshot_json,
                ),
            )
            cursor.execute(
                """
                INSERT INTO lance_datasets (
                    project_id, dataset_id, schema_snapshot_id, frequency_hz,
                    fingerprint, dataset_uri
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (project_id, dataset_id) DO NOTHING
                """,
                (
                    snapshot.project_id,
                    snapshot.dataset_id,
                    snapshot.schema_snapshot_id,
                    snapshot.frequency_hz,
                    snapshot.fingerprint,
                    dataset_uri,
                ),
            )
            cursor.execute(
                """
                SELECT schema_snapshot_id, frequency_hz, fingerprint, dataset_uri
                FROM lance_datasets WHERE project_id = %s AND dataset_id = %s
                  AND organization_id = NULLIF(current_setting('app.organization_id', true), '')
                """,
                (snapshot.project_id, snapshot.dataset_id),
            )
            row = cursor.fetchone()
            expected = (
                snapshot.schema_snapshot_id,
                snapshot.frequency_hz,
                snapshot.fingerprint,
                dataset_uri,
            )
            if row is None or tuple(row) != expected:
                raise SchemaIncompatibleError(
                    "dataset is already registered with a different schema or URI"
                )

    def schema_for(self, project_id: str, dataset_id: str) -> DatasetSchemaSnapshot | None:
        with self._transaction() as cursor:
            cursor.execute(
                """
                SELECT s.snapshot_json
                FROM lance_datasets d
                JOIN lance_schema_snapshots s
                  ON s.project_id = d.project_id
                 AND s.organization_id = d.organization_id
                 AND s.dataset_id = d.dataset_id
                 AND s.schema_snapshot_id = d.schema_snapshot_id
                WHERE d.project_id = %s AND d.dataset_id = %s
                  AND d.organization_id = NULLIF(current_setting('app.organization_id', true), '')
                """,
                (project_id, dataset_id),
            )
            row = cursor.fetchone()
        return None if row is None else _snapshot_from_db(row[0])

    def find_idempotent(
        self,
        project_id: str,
        dataset_id: str,
        idempotency_key: tuple[str, str, str],
    ) -> StorageCommitReceipt | None:
        with self._transaction() as cursor:
            cursor.execute(
                """
                SELECT receipt_json FROM lance_dataset_versions
                WHERE project_id = %s AND dataset_id = %s
                  AND rollout_id = %s AND source_sha256 = %s
                  AND converter_version = %s
                  AND organization_id = NULLIF(current_setting('app.organization_id', true), '')
                """,
                (project_id, dataset_id, *idempotency_key),
            )
            row = cursor.fetchone()
        return None if row is None else _receipt_from_db(row[0])

    def has_storage_commit(self, storage_commit_id: str) -> bool:
        with self._transaction() as cursor:
            cursor.execute(
                """SELECT 1 FROM lance_dataset_versions WHERE storage_commit_id = %s
                AND organization_id = NULLIF(current_setting('app.organization_id', true), '')""",
                (storage_commit_id,),
            )
            return cursor.fetchone() is not None

    def record_commit(self, receipt: StorageCommitReceipt) -> None:
        manifest = receipt.manifest
        version = receipt.version_ref
        with self._transaction() as cursor:
            cursor.execute(
                """
                SELECT current_version FROM lance_datasets
                WHERE project_id = %s AND dataset_id = %s
                  AND organization_id = NULLIF(current_setting('app.organization_id', true), '')
                FOR UPDATE
                """,
                (manifest.project_id, manifest.dataset_id),
            )
            row = cursor.fetchone()
            if row is None:
                raise KeyError((manifest.project_id, manifest.dataset_id))
            current = int(row[0])
            cursor.execute(
                """SELECT receipt_json FROM lance_dataset_versions WHERE storage_commit_id = %s
                AND organization_id = NULLIF(current_setting('app.organization_id', true), '')""",
                (receipt.storage_commit_id,),
            )
            existing = cursor.fetchone()
            if existing is not None:
                if _receipt_from_db(existing[0]) != receipt:
                    raise CatalogConflictError("storage commit receipt changed")
                return
            if version.version != current + 1:
                raise DatasetReconciliationRequired(
                    f"cannot index version {version.version}; expected {current + 1}"
                )
            cursor.execute(
                """
                INSERT INTO lance_dataset_versions (
                    project_id, dataset_id, version, schema_snapshot_id,
                    frequency_hz, fingerprint, content_hash, dataset_uri,
                    lance_version, storage_commit_id, rollout_id, source_sha256,
                    converter_version, committed_rollouts, receipt_json, created_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    CAST(%s AS jsonb), CAST(%s AS jsonb), %s
                )
                """,
                (
                    version.project_id,
                    version.dataset_id,
                    version.version,
                    version.schema_snapshot_id,
                    version.frequency_hz,
                    version.schema_fingerprint,
                    version.content_hash,
                    version.dataset_uri,
                    version.lance_version,
                    version.storage_commit_id,
                    manifest.rollout_id,
                    manifest.source_sha256,
                    manifest.converter_version,
                    _dump_json(version.committed_rollouts),
                    receipt.model_dump_json(),
                    version.created_at,
                ),
            )
            cursor.execute(
                """
                INSERT INTO lance_rollout_lineage (
                    project_id, dataset_id, rollout_id, version_added,
                    source_sha256, converter_version, schema_snapshot_id,
                    fingerprint, fragment_uri, fragment_content_hash,
                    step_count, storage_commit_id
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    manifest.project_id,
                    manifest.dataset_id,
                    manifest.rollout_id,
                    version.version,
                    manifest.source_sha256,
                    manifest.converter_version,
                    manifest.schema_snapshot_id,
                    manifest.schema_fingerprint,
                    manifest.fragment_uri,
                    manifest.content_hash,
                    manifest.step_count,
                    receipt.storage_commit_id,
                ),
            )
            cursor.execute(
                """
                UPDATE lance_datasets SET current_version = %s, updated_at = now()
                WHERE project_id = %s AND dataset_id = %s
                  AND organization_id = NULLIF(current_setting('app.organization_id', true), '')
                """,
                (version.version, manifest.project_id, manifest.dataset_id),
            )
            cursor.execute(
                "DELETE FROM lance_pending_reconciliation WHERE storage_commit_id = %s",
                (receipt.storage_commit_id,),
            )

    def record_pending(self, pending: PendingReconciliation) -> None:
        with self._transaction() as cursor:
            cursor.execute(
                """
                INSERT INTO lance_pending_reconciliation (
                    storage_commit_id, project_id, dataset_id, dataset_uri,
                    lance_version, last_error, first_seen_at, last_attempt_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (storage_commit_id) DO UPDATE SET
                    last_error = EXCLUDED.last_error,
                    attempt_count = lance_pending_reconciliation.attempt_count + 1,
                    last_attempt_at = now()
                """,
                (
                    pending.storage_commit_id,
                    pending.project_id,
                    pending.dataset_id,
                    pending.dataset_uri,
                    pending.lance_version,
                    pending.error,
                    pending.created_at,
                ),
            )

    def list_versions(self, project_id: str, dataset_id: str) -> tuple[DatasetVersionRef, ...]:
        with self._transaction() as cursor:
            cursor.execute(
                """
                SELECT receipt_json FROM lance_dataset_versions
                WHERE project_id = %s AND dataset_id = %s
                  AND organization_id = NULLIF(current_setting('app.organization_id', true), '')
                ORDER BY version
                """,
                (project_id, dataset_id),
            )
            rows = cursor.fetchall()
        return tuple(_receipt_from_db(row[0]).version_ref for row in rows)

    def lineage(
        self, project_id: str, dataset_id: str, rollout_id: str, version: int
    ) -> RolloutLineage:
        with self._transaction() as cursor:
            cursor.execute(
                """
                SELECT receipt_json FROM lance_dataset_versions
                WHERE project_id = %s AND dataset_id = %s AND version = %s
                  AND organization_id = NULLIF(current_setting('app.organization_id', true), '')
                """,
                (project_id, dataset_id, version),
            )
            version_row = cursor.fetchone()
            cursor.execute(
                """
                SELECT v.receipt_json
                FROM lance_rollout_lineage l
                JOIN lance_dataset_versions v
                  ON v.storage_commit_id = l.storage_commit_id
                 AND v.organization_id = l.organization_id
                WHERE l.project_id = %s AND l.dataset_id = %s
                  AND l.rollout_id = %s AND l.version_added <= %s
                  AND l.organization_id = NULLIF(current_setting('app.organization_id', true), '')
                ORDER BY l.version_added DESC LIMIT 1
                """,
                (project_id, dataset_id, rollout_id, version),
            )
            lineage_row = cursor.fetchone()
        if version_row is None or lineage_row is None:
            raise KeyError((project_id, dataset_id, version, rollout_id))
        selected = _receipt_from_db(version_row[0]).version_ref
        source = _receipt_from_db(lineage_row[0]).manifest
        return RolloutLineage(
            project_id=project_id,
            dataset_id=dataset_id,
            dataset_version=version,
            rollout_id=rollout_id,
            source_sha256=source.source_sha256,
            converter_version=source.converter_version,
            schema_snapshot_id=source.schema_snapshot_id,
            schema_fingerprint=source.schema_fingerprint,
            fragment_uri=source.fragment_uri,
            fragment_content_hash=source.content_hash,
            dataset_uri=selected.dataset_uri,
            lance_version=selected.lance_version,
        )
