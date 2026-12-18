"""PostgreSQL durable governance state adapter for P19 audit governance."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import uuid4

from hc_data_platform.core.events import DomainEventEnvelope

from ..models import (
    AuditExportArtifact,
    AuditExportJob,
    AuditExportProgress,
    AuditLegalHold,
    AuditRetentionPolicy,
    AuditScope,
)

Clock = Callable[[], datetime]
_EXPORT_WINDOW = timedelta(days=3660)
_DOWNLOAD_TTL = timedelta(minutes=15)
from ..governance import (
    _etag_conflict,
    _idempotency_conflict,
    _policy_etag,
    _region,
)


class PostgresAuditGovernanceRepository:
    """Durable governance state under request-selected PostgreSQL RLS."""

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._factory = connection_factory

    @contextmanager
    def _db(self) -> Iterator[tuple[Any, Any]]:
        connection = self._factory()
        cursor = connection.cursor()
        try:
            yield connection, cursor
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    @staticmethod
    def _row(cursor: Any, raw: object) -> dict[str, object]:
        if isinstance(raw, Mapping):
            return {str(key): value for key, value in raw.items()}
        names = tuple(str(column[0]) for column in cursor.description)
        return dict(zip(names, cast(Sequence[object], raw), strict=True))

    @staticmethod
    def _scope(row: Mapping[str, object]) -> AuditScope:
        region = str(row["region_code"])
        return AuditScope(
            organization_id=str(row["organization_id"]),
            project_id=str(row["project_id"]),
            region_code=region or None,
        )

    def _one(self, query: str, params: Sequence[object]) -> dict[str, object] | None:
        with self._db() as (_, cursor):
            cursor.execute(query, params)
            raw = cursor.fetchone()
            return None if raw is None else self._row(cursor, raw)

    def get_policy(self, scope: AuditScope) -> AuditRetentionPolicy | None:
        row = self._one(
            """SELECT * FROM core.audit_retention_policies
               WHERE organization_id = %s AND project_id = %s AND region_code = %s""",
            (scope.organization_id, scope.project_id, _region(scope.region_code)),
        )
        return (
            None
            if row is None
            else AuditRetentionPolicy(
                scope=self._scope(row),
                policy_version=int(str(row["policy_version"])),
                standard_days=int(str(row["standard_days"])),
                security_days=int(str(row["security_days"])),
                etag=str(row["etag"]),
                updated_by=str(row["updated_by"]),
                updated_at=cast(datetime, row["updated_at"]),
            )
        )

    def put_policy(self, policy: AuditRetentionPolicy, *, if_match: str) -> AuditRetentionPolicy:
        with self._db() as (connection, cursor):
            try:
                current = self.get_policy(policy.scope)
                expected = current.etag if current else _policy_etag(policy.scope, 0, 365, 2555)
                if expected != if_match:
                    raise _etag_conflict(expected)
                cursor.execute(
                    """INSERT INTO core.audit_retention_policies (
                           project_id, region_code, organization_id, policy_version,
                           standard_days, security_days, etag, updated_by, updated_at
                       ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (organization_id, project_id, region_code) DO UPDATE SET
                           organization_id=EXCLUDED.organization_id,
                           policy_version=EXCLUDED.policy_version,
                           standard_days=EXCLUDED.standard_days,
                           security_days=EXCLUDED.security_days,
                           etag=EXCLUDED.etag, updated_by=EXCLUDED.updated_by,
                           updated_at=EXCLUDED.updated_at
                        WHERE core.audit_retention_policies.etag = %s""",
                    (
                        policy.scope.project_id,
                        _region(policy.scope.region_code),
                        policy.scope.organization_id,
                        policy.policy_version,
                        policy.standard_days,
                        policy.security_days,
                        policy.etag,
                        policy.updated_by,
                        policy.updated_at,
                        if_match,
                    ),
                )
                if cursor.rowcount != 1:
                    raise _etag_conflict(expected)
                connection.commit()
                return policy
            except BaseException:
                connection.rollback()
                raise

    def list_holds(self, scope: AuditScope) -> tuple[AuditLegalHold, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """SELECT *
                     FROM core.audit_legal_holds
                    WHERE organization_id = %s AND project_id = %s AND region_code = %s
                    ORDER BY created_at DESC, hold_id DESC""",
                (scope.organization_id, scope.project_id, _region(scope.region_code)),
            )
            rows = [self._row(cursor, raw) for raw in cursor.fetchall()]
            return tuple(self._hold(row) for row in rows)

    def _hold(self, row: Mapping[str, object]) -> AuditLegalHold:
        return AuditLegalHold(
            hold_id=str(row["hold_id"]),
            scope=self._scope(row),
            reason=str(row["reason"]),
            occurred_from=cast(datetime, row["occurred_from"]),
            occurred_to=cast(datetime, row["occurred_to"]),
            status=cast(Any, str(row["status"])),
            created_by=str(row["created_by"]),
            created_at=cast(datetime, row["created_at"]),
            released_by=None if row.get("released_by") is None else str(row["released_by"]),
            released_at=cast(datetime | None, row.get("released_at")),
        )

    def create_hold(self, hold: AuditLegalHold) -> AuditLegalHold:
        with self._db() as (connection, cursor):
            try:
                cursor.execute(
                    """INSERT INTO core.audit_legal_holds (
                           hold_id, project_id, region_code, organization_id, reason,
                           occurred_from, occurred_to, status, created_by, created_at
                       ) VALUES (%s,%s,%s,%s,%s,%s,%s,'ACTIVE',%s,%s)""",
                    (
                        hold.hold_id,
                        hold.scope.project_id,
                        _region(hold.scope.region_code),
                        hold.scope.organization_id,
                        hold.reason,
                        hold.occurred_from,
                        hold.occurred_to,
                        hold.created_by,
                        hold.created_at,
                    ),
                )
                connection.commit()
                return hold
            except BaseException:
                connection.rollback()
                raise

    def release_hold(
        self, scope: AuditScope, hold_id: str, *, actor_id: str, released_at: datetime
    ) -> AuditLegalHold | None:
        with self._db() as (connection, cursor):
            try:
                cursor.execute(
                    """UPDATE core.audit_legal_holds
                          SET status = 'RELEASED', released_by = %s, released_at = %s
                        WHERE hold_id = %s AND organization_id = %s
                          AND project_id = %s AND region_code = %s
                          AND status = 'ACTIVE'
                        RETURNING *""",
                    (
                        actor_id,
                        released_at,
                        hold_id,
                        scope.organization_id,
                        scope.project_id,
                        _region(scope.region_code),
                    ),
                )
                raw = cursor.fetchone()
                if raw is None:
                    connection.rollback()
                    existing = self._one(
                        """SELECT * FROM core.audit_legal_holds
                            WHERE hold_id = %s AND organization_id = %s
                              AND project_id = %s AND region_code = %s""",
                        (
                            hold_id,
                            scope.organization_id,
                            scope.project_id,
                            _region(scope.region_code),
                        ),
                    )
                    return None if existing is None else self._hold(existing)
                row = self._row(cursor, raw)
                connection.commit()
                return self._hold(row)
            except BaseException:
                connection.rollback()
                raise

    def _job(self, row: Mapping[str, object]) -> AuditExportJob:
        artifact = None
        if row.get("artifact_sha256") is not None:
            artifact = AuditExportArtifact(
                sha256=str(row["artifact_sha256"]), size_bytes=str(row["artifact_size_bytes"])
            )
        return AuditExportJob(
            job_id=str(row["job_id"]),
            scope=self._scope(row),
            status=cast(Any, str(row["status"])),
            progress=AuditExportProgress(
                exported_event_count=int(str(row["exported_event_count"])),
                scanned_page_count=int(str(row["scanned_page_count"])),
            ),
            occurred_from=cast(datetime, row["occurred_from"]),
            occurred_to=cast(datetime, row["occurred_to"]),
            created_by=str(row["created_by"]),
            created_at=cast(datetime, row["created_at"]),
            updated_at=cast(datetime, row["updated_at"]),
            artifact=artifact,
            error_code=None if row.get("error_code") is None else str(row["error_code"]),
            error_message=None if row.get("error_message") is None else str(row["error_message"]),
        )

    def create_export(
        self,
        job: AuditExportJob,
        *,
        idempotency_key: str,
        request_fingerprint: str,
        execution_event: DomainEventEnvelope,
    ) -> tuple[AuditExportJob, bool]:
        with self._db() as (connection, cursor):
            try:
                cursor.execute(
                    """INSERT INTO core.audit_export_jobs (
                           job_id, project_id, region_code, organization_id,
                           idempotency_key, request_fingerprint, status,
                           occurred_from, occurred_to, created_by, created_at, updated_at
                       ) VALUES (%s,%s,%s,%s,%s,%s,'QUEUED',%s,%s,%s,%s,%s)
                       ON CONFLICT (organization_id, project_id, region_code, idempotency_key)
                       DO NOTHING
                       RETURNING *""",
                    (
                        job.job_id,
                        job.scope.project_id,
                        _region(job.scope.region_code),
                        job.scope.organization_id,
                        idempotency_key,
                        request_fingerprint,
                        job.occurred_from,
                        job.occurred_to,
                        job.created_by,
                        job.created_at,
                        job.updated_at,
                    ),
                )
                raw = cursor.fetchone()
                if raw is None:
                    cursor.execute(
                        """SELECT * FROM core.audit_export_jobs
                            WHERE organization_id = %s AND project_id = %s AND region_code = %s
                              AND idempotency_key = %s""",
                        (
                            job.scope.organization_id,
                            job.scope.project_id,
                            _region(job.scope.region_code),
                            idempotency_key,
                        ),
                    )
                    raw = cursor.fetchone()
                    row = self._row(cursor, raw)
                    if str(row["request_fingerprint"]) != request_fingerprint:
                        raise _idempotency_conflict()
                    connection.commit()
                    return self._job(row), False
                else:
                    row = self._row(cursor, raw)
                self._insert_outbox(cursor, execution_event)
                connection.commit()
                return self._job(row), True
            except BaseException:
                connection.rollback()
                raise

    def get_export(self, scope: AuditScope, job_id: str) -> AuditExportJob | None:
        row = self._one(
            """SELECT * FROM core.audit_export_jobs
                WHERE job_id = %s AND organization_id = %s
                  AND project_id = %s AND region_code = %s""",
            (
                job_id,
                scope.organization_id,
                scope.project_id,
                _region(scope.region_code),
            ),
        )
        return None if row is None else self._job(row)

    def save_export(self, job: AuditExportJob, *, expected_statuses: frozenset[str]) -> bool:
        with self._db() as (connection, cursor):
            try:
                artifact_key = f"audit-exports/{job.job_id}/events.jsonl" if job.artifact else None
                cursor.execute(
                    """UPDATE core.audit_export_jobs
                          SET status = %s,
                              exported_event_count = %s,
                              scanned_page_count = %s,
                              artifact_key = %s,
                              artifact_sha256 = %s,
                              artifact_size_bytes = %s,
                              error_code = %s,
                              error_message = %s,
                              updated_at = %s
                        WHERE job_id = %s AND organization_id = %s
                          AND project_id = %s AND region_code = %s
                          AND status = ANY(%s)""",
                    (
                        job.status,
                        job.progress.exported_event_count,
                        job.progress.scanned_page_count,
                        artifact_key,
                        None if job.artifact is None else job.artifact.sha256,
                        None if job.artifact is None else int(job.artifact.size_bytes),
                        job.error_code,
                        job.error_message,
                        job.updated_at,
                        job.job_id,
                        job.scope.organization_id,
                        job.scope.project_id,
                        _region(job.scope.region_code),
                        list(expected_statuses),
                    ),
                )
                changed = int(cursor.rowcount) == 1
                connection.commit()
                return changed
            except BaseException:
                connection.rollback()
                raise

    @staticmethod
    def _insert_outbox(cursor: Any, event: DomainEventEnvelope) -> None:
        if event.organization_id is None:
            raise ValueError("audit outbox event requires organization identity")
        cursor.execute(
            """INSERT INTO core.outbox_events (
                   event_id, organization_id, project_id, region_code,
                   event_type, envelope, occurred_at
               ) VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s)""",
            (
                event.event_id,
                event.organization_id,
                event.project_id,
                event.region_code,
                event.event_type,
                event.model_dump_json(),
                event.occurred_at,
            ),
        )

    def requeue_export(
        self,
        job: AuditExportJob,
        *,
        expected_statuses: frozenset[str],
        execution_event: DomainEventEnvelope,
    ) -> bool:
        with self._db() as (connection, cursor):
            try:
                artifact_key = None
                cursor.execute(
                    """UPDATE core.audit_export_jobs
                          SET status = %s,
                              exported_event_count = %s,
                              scanned_page_count = %s,
                              artifact_key = %s,
                              artifact_sha256 = %s,
                              artifact_size_bytes = %s,
                              error_code = %s,
                              error_message = %s,
                              updated_at = %s
                        WHERE job_id = %s AND organization_id = %s
                          AND project_id = %s AND region_code = %s
                          AND status = ANY(%s)""",
                    (
                        job.status,
                        job.progress.exported_event_count,
                        job.progress.scanned_page_count,
                        artifact_key,
                        None,
                        None,
                        job.error_code,
                        job.error_message,
                        job.updated_at,
                        job.job_id,
                        job.scope.organization_id,
                        job.scope.project_id,
                        _region(job.scope.region_code),
                        list(expected_statuses),
                    ),
                )
                changed = int(cursor.rowcount) == 1
                if changed:
                    self._insert_outbox(cursor, execution_event)
                connection.commit()
                return changed
            except BaseException:
                connection.rollback()
                raise

    def append_audit(
        self,
        *,
        scope: AuditScope,
        actor_id: str,
        request_id: str,
        action: str,
        resource_type: str,
        resource_id: str,
        details: Mapping[str, object],
        occurred_at: datetime,
    ) -> None:
        with self._db() as (connection, cursor):
            try:
                cursor.execute(
                    """INSERT INTO core.audit_events (
                           audit_id, organization_id, project_id, region_code, actor_id, action,
                           resource_type, resource_id, request_id, details, occurred_at
                       ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)""",
                    (
                        str(uuid4()),
                        scope.organization_id,
                        scope.project_id,
                        scope.region_code,
                        actor_id,
                        action,
                        resource_type,
                        resource_id,
                        request_id,
                        json.dumps(dict(details), sort_keys=True),
                        occurred_at,
                    ),
                )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
