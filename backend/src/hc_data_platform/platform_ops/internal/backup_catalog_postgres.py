"""PostgreSQL adapter for the rebuildable platform backup catalog."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol, cast
from uuid import uuid4

from hc_data_platform.core.dbapi import normalize_postgres_dsn, pooled_psycopg_connect

from .backup_catalog_models import (
    BackupCatalogAuditContext,
    BackupCatalogAuditEvent,
    BackupCatalogEntry,
    BackupCatalogError,
    BackupCatalogListItem,
    BackupCatalogPage,
    BackupCatalogRecord,
    BackupCatalogStatusFact,
    CatalogStatus,
    _audit_event,
    _create_status_facts,
    _decode_cursor,
    _encode_cursor,
    _entry_from_verified,
    _entry_identity,
    _record,
    _status_fact_from_verified,
    _utc_now,
    _verification_audit_event,
    _VerificationFactLike,
    _VerifiedManifestLike,
)


class DbApiCursor(Protocol):
    description: Sequence[Sequence[object] | object] | None

    def execute(self, query: str, params: Sequence[object] | None = None) -> object: ...

    def fetchone(self) -> Mapping[str, Any] | None: ...

    def fetchall(self) -> Sequence[Mapping[str, Any]]: ...


class DbApiConnection(Protocol):
    def __enter__(self) -> DbApiConnection: ...

    def __exit__(self, *args: object) -> None: ...

    def cursor(self) -> DbApiCursor: ...


class PostgresBackupCatalogRepository:
    """Global PostgreSQL catalog adapter with same-transaction P19 audit."""

    def __init__(self, connection_factory: Callable[[], DbApiConnection]) -> None:
        self._connection_factory = connection_factory

    @classmethod
    def from_dsn(cls, dsn: str) -> PostgresBackupCatalogRepository:
        normalized = normalize_postgres_dsn(dsn)

        def connect() -> DbApiConnection:
            from psycopg.rows import dict_row

            return cast(DbApiConnection, pooled_psycopg_connect(normalized, row_factory=dict_row))

        return cls(connect)

    def import_created_manifest(
        self,
        verified: _VerifiedManifestLike,
        *,
        creation_operation_id: str,
        verification_fact: _VerificationFactLike,
        audit: BackupCatalogAuditContext,
    ) -> BackupCatalogRecord:
        candidate = _entry_from_verified(verified, cataloged_at=_utc_now())
        expected = _create_status_facts(
            verified,
            verification_fact,
            creation_operation_id=creation_operation_id,
            audit=audit,
            first_status_event_id=1,
        )
        try:
            with self._connection_factory() as connection:
                cursor = connection.cursor()
                self._insert_entry(cursor, candidate)
                entry = self._lock_entry(cursor, candidate)
                cursor.execute(
                    """
                    SELECT * FROM platform.backup_catalog_status_facts
                    WHERE backup_id = %s
                    ORDER BY status_event_id
                    """,
                    (candidate.backup_id,),
                )
                existing = tuple(
                    BackupCatalogStatusFact.model_validate(row) for row in cursor.fetchall()
                )
                if existing:
                    comparable_existing = tuple(
                        fact.model_dump(exclude={"status_event_id"}) for fact in existing[:3]
                    )
                    comparable_expected = tuple(
                        fact.model_dump(exclude={"status_event_id"}) for fact in expected
                    )
                    if len(existing) < 3 or comparable_existing != comparable_expected:
                        raise BackupCatalogError(
                            "BACKUP_CATALOG_OPERATION_CONFLICT",
                            "the backup creation operations are bound to different catalog facts",
                        )
                    return _record(entry, existing)
                for fact in expected:
                    self._insert_status_fact(cursor, fact)
                self._insert_platform_audit(
                    cursor,
                    _audit_event(
                        verified,
                        audit=audit,
                        action="platform.backup.catalog.created",
                    ),
                )
                return self._record_from_cursor(cursor, entry)
        except BackupCatalogError:
            raise
        except Exception as exc:
            code = _database_contract_code(exc)
            if code is not None:
                raise BackupCatalogError(code, "the backup catalog rejected the append") from exc
            raise

    def import_rebuilt_manifest(
        self,
        verified: _VerifiedManifestLike,
        *,
        verification_fact: _VerificationFactLike,
        audit: BackupCatalogAuditContext,
    ) -> BackupCatalogRecord:
        candidate = _entry_from_verified(verified, cataloged_at=_utc_now())
        try:
            with self._connection_factory() as connection:
                cursor = connection.cursor()
                cursor.execute(
                    """
                    INSERT INTO platform.backup_catalog_entries (
                        backup_id, format_version, mode, source_platform_id,
                        source_environment_id, repository_id, manifest_uri,
                        manifest_sha256, signature_sha256, signer_public_key_sha256,
                        release_manifest_sha256, migration_manifest_sha256,
                        backup_created_at, backup_completed_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                    )
                    ON CONFLICT (backup_id) DO NOTHING
                    """,
                    (
                        candidate.backup_id,
                        candidate.format_version,
                        candidate.mode,
                        candidate.source_platform_id,
                        candidate.source_environment_id,
                        candidate.repository_id,
                        candidate.manifest_uri,
                        candidate.manifest_sha256,
                        candidate.signature_sha256,
                        candidate.signer_public_key_sha256,
                        candidate.release_manifest_sha256,
                        candidate.migration_manifest_sha256,
                        candidate.backup_created_at,
                        candidate.backup_completed_at,
                    ),
                )
                cursor.execute(
                    """
                    SELECT * FROM platform.backup_catalog_entries
                    WHERE backup_id = %s
                    FOR UPDATE
                    """,
                    (candidate.backup_id,),
                )
                entry_row = cursor.fetchone()
                if entry_row is None:
                    raise RuntimeError("backup catalog insert returned no durable entry")
                entry = BackupCatalogEntry.model_validate(entry_row)
                if _entry_identity(entry) != _entry_identity(candidate):
                    raise BackupCatalogError(
                        "BACKUP_CATALOG_IDENTITY_CONFLICT",
                        "the backup ID is already bound to different immutable manifest facts",
                    )

                cursor.execute(
                    """
                    SELECT * FROM platform.backup_catalog_status_facts
                    WHERE backup_id = %s AND operation_id = %s
                    """,
                    (candidate.backup_id, verification_fact.operation_id),
                )
                existing_fact_row = cursor.fetchone()
                candidate_fact = _status_fact_from_verified(
                    verified,
                    verification_fact,
                    audit=audit,
                    status_event_id=1,
                )
                if existing_fact_row is not None:
                    existing_fact = BackupCatalogStatusFact.model_validate(existing_fact_row)
                    if existing_fact.model_dump(exclude={"status_event_id"}) != (
                        candidate_fact.model_dump(exclude={"status_event_id"})
                    ):
                        raise BackupCatalogError(
                            "BACKUP_CATALOG_OPERATION_CONFLICT",
                            "the verification operation is bound to different catalog facts",
                        )
                    return self._record_from_cursor(cursor, entry)

                cursor.execute(
                    """
                    INSERT INTO platform.backup_catalog_status_facts (
                        backup_id, status, source_kind, operation_id, evidence_uri,
                        evidence_sha256, failure_code, recorded_by, request_id, occurred_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, NULL, %s, %s, %s)
                    RETURNING status_event_id
                    """,
                    (
                        candidate_fact.backup_id,
                        candidate_fact.status,
                        candidate_fact.source_kind,
                        candidate_fact.operation_id,
                        candidate_fact.evidence_uri,
                        candidate_fact.evidence_sha256,
                        candidate_fact.recorded_by,
                        candidate_fact.request_id,
                        candidate_fact.occurred_at,
                    ),
                )
                if cursor.fetchone() is None:
                    raise RuntimeError("backup catalog status append returned no event")
                self._insert_platform_audit(cursor, _audit_event(verified, audit=audit))
                return self._record_from_cursor(cursor, entry)
        except BackupCatalogError:
            raise
        except Exception as exc:
            code = _database_contract_code(exc)
            if code is not None:
                raise BackupCatalogError(code, "the backup catalog rejected the append") from exc
            raise

    def get(self, backup_id: str) -> BackupCatalogRecord | None:
        with self._connection_factory() as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT * FROM platform.backup_catalog_entries WHERE backup_id = %s",
                (backup_id,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            return self._record_from_cursor(cursor, BackupCatalogEntry.model_validate(row))

    def list_page(
        self,
        *,
        source_environment_id: str,
        status: CatalogStatus | None,
        cursor: str | None,
        limit: int,
    ) -> BackupCatalogPage:
        boundary = _decode_cursor(cursor)
        with self._connection_factory() as connection:
            cursor_handle = connection.cursor()
            cursor_handle.execute("SELECT statement_timestamp() AS observed_at")
            observed_row = cursor_handle.fetchone()
            if observed_row is None:
                raise RuntimeError("backup catalog database clock returned no value")
            clauses = ["source_environment_id = %s"]
            parameters: list[object] = [source_environment_id]
            if status is not None:
                clauses.append("status = %s")
                parameters.append(status)
            if boundary is not None:
                clauses.append("(backup_completed_at, backup_id) < (%s, %s)")
                parameters.extend(boundary)
            parameters.append(limit + 1)
            cursor_handle.execute(
                f"""
                SELECT backup_id, format_version, mode, status,
                       source_environment_id, repository_id, release_manifest_sha256,
                       backup_created_at, backup_completed_at, status_occurred_at
                FROM platform.backup_catalog_current
                WHERE {" AND ".join(clauses)}
                ORDER BY backup_completed_at DESC, backup_id DESC
                LIMIT %s
                """,
                parameters,
            )
            selected = tuple(
                BackupCatalogListItem.model_validate(row) for row in cursor_handle.fetchall()
            )
        page_items = selected[:limit]
        next_cursor = (
            _encode_cursor(page_items[-1]) if len(selected) > limit and page_items else None
        )
        return BackupCatalogPage(
            observed_at=observed_row["observed_at"],
            count=len(page_items),
            items=page_items,
            next_cursor=next_cursor,
        )

    def append_integrity_verification(
        self,
        backup_id: str,
        *,
        operation_id: str,
        evidence_uri: str,
        evidence_sha256: str,
        verifier_identity: str,
        verified_at: datetime,
        audit: BackupCatalogAuditContext,
    ) -> BackupCatalogRecord:
        try:
            with self._connection_factory() as connection:
                cursor = connection.cursor()
                cursor.execute(
                    "SELECT * FROM platform.backup_catalog_entries WHERE backup_id = %s FOR UPDATE",
                    (backup_id,),
                )
                entry_row = cursor.fetchone()
                if entry_row is None:
                    raise BackupCatalogError(
                        "BACKUP_CATALOG_NOT_FOUND", "the backup catalog entry was not found"
                    )
                entry = BackupCatalogEntry.model_validate(entry_row)
                candidate = BackupCatalogStatusFact(
                    status_event_id=1,
                    backup_id=backup_id,
                    status="INTEGRITY_VERIFIED",
                    source_kind="VERIFY",
                    operation_id=operation_id,
                    evidence_uri=evidence_uri,
                    evidence_sha256=evidence_sha256,
                    failure_code=None,
                    recorded_by=verifier_identity,
                    request_id=audit.request_id,
                    occurred_at=verified_at,
                )
                cursor.execute(
                    """
                    SELECT * FROM platform.backup_catalog_status_facts
                    WHERE backup_id = %s AND operation_id = %s
                    """,
                    (backup_id, operation_id),
                )
                existing_row = cursor.fetchone()
                if existing_row is not None:
                    existing = BackupCatalogStatusFact.model_validate(existing_row)
                    if existing.model_dump(exclude={"status_event_id"}) != candidate.model_dump(
                        exclude={"status_event_id"}
                    ):
                        raise BackupCatalogError(
                            "BACKUP_CATALOG_OPERATION_CONFLICT",
                            "the verification operation is bound to different catalog facts",
                        )
                    return self._record_from_cursor(cursor, entry)
                self._insert_status_fact(cursor, candidate)
                record = self._record_from_cursor(cursor, entry)
                self._insert_platform_audit(
                    cursor,
                    _verification_audit_event(record, audit=audit),
                )
                return record
        except BackupCatalogError:
            raise
        except Exception as exc:
            code = _database_contract_code(exc)
            if code is not None:
                raise BackupCatalogError(code, "the backup catalog rejected the append") from exc
            raise

    @staticmethod
    def _insert_entry(cursor: DbApiCursor, candidate: BackupCatalogEntry) -> None:
        cursor.execute(
            """
            INSERT INTO platform.backup_catalog_entries (
                backup_id, format_version, mode, source_platform_id,
                source_environment_id, repository_id, manifest_uri,
                manifest_sha256, signature_sha256, signer_public_key_sha256,
                release_manifest_sha256, migration_manifest_sha256,
                backup_created_at, backup_completed_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
            )
            ON CONFLICT (backup_id) DO NOTHING
            """,
            (
                candidate.backup_id,
                candidate.format_version,
                candidate.mode,
                candidate.source_platform_id,
                candidate.source_environment_id,
                candidate.repository_id,
                candidate.manifest_uri,
                candidate.manifest_sha256,
                candidate.signature_sha256,
                candidate.signer_public_key_sha256,
                candidate.release_manifest_sha256,
                candidate.migration_manifest_sha256,
                candidate.backup_created_at,
                candidate.backup_completed_at,
            ),
        )

    @staticmethod
    def _lock_entry(cursor: DbApiCursor, candidate: BackupCatalogEntry) -> BackupCatalogEntry:
        cursor.execute(
            "SELECT * FROM platform.backup_catalog_entries WHERE backup_id = %s FOR UPDATE",
            (candidate.backup_id,),
        )
        entry_row = cursor.fetchone()
        if entry_row is None:
            raise RuntimeError("backup catalog insert returned no durable entry")
        entry = BackupCatalogEntry.model_validate(entry_row)
        if _entry_identity(entry) != _entry_identity(candidate):
            raise BackupCatalogError(
                "BACKUP_CATALOG_IDENTITY_CONFLICT",
                "the backup ID is already bound to different immutable manifest facts",
            )
        return entry

    @staticmethod
    def _insert_status_fact(cursor: DbApiCursor, fact: BackupCatalogStatusFact) -> None:
        cursor.execute(
            """
            INSERT INTO platform.backup_catalog_status_facts (
                backup_id, status, source_kind, operation_id, evidence_uri,
                evidence_sha256, failure_code, recorded_by, request_id, occurred_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING status_event_id
            """,
            (
                fact.backup_id,
                fact.status,
                fact.source_kind,
                fact.operation_id,
                fact.evidence_uri,
                fact.evidence_sha256,
                fact.failure_code,
                fact.recorded_by,
                fact.request_id,
                fact.occurred_at,
            ),
        )
        if cursor.fetchone() is None:
            raise RuntimeError("backup catalog status append returned no event")

    @staticmethod
    def _record_from_cursor(
        cursor: DbApiCursor,
        entry: BackupCatalogEntry,
    ) -> BackupCatalogRecord:
        cursor.execute(
            """
            SELECT * FROM platform.backup_catalog_status_facts
            WHERE backup_id = %s
            ORDER BY status_event_id
            """,
            (entry.backup_id,),
        )
        facts = tuple(BackupCatalogStatusFact.model_validate(row) for row in cursor.fetchall())
        return _record(entry, facts)

    @staticmethod
    def _insert_platform_audit(cursor: DbApiCursor, event: BackupCatalogAuditEvent) -> None:
        cursor.execute(
            """
            INSERT INTO access_control.audit_events (
                event_id, scope_kind, organization_id, project_id, actor_id, action,
                resource_type, resource_id, request_id, outcome, safe_details
            ) VALUES (
                %s, 'PLATFORM', NULL, NULL, %s, %s, %s, %s, %s, %s, %s::jsonb
            )
            """,
            (
                uuid4(),
                event.actor_id,
                event.action,
                event.resource_type,
                event.resource_id,
                event.request_id,
                event.outcome,
                json.dumps(dict(event.safe_details), ensure_ascii=False, sort_keys=True),
            ),
        )


def _database_contract_code(error: BaseException) -> str | None:
    value = str(error).partition("\n")[0].strip()
    if value.startswith("PLATFORM_BACKUP_") and value.replace("_", "").isalnum():
        return value
    return None
