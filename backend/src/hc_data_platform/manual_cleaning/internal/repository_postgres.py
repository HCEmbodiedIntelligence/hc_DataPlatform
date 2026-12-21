"""PostgreSQL write adapter and package-discard helper for manual_cleaning."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

from hc_data_platform.core.errors import problem

from ..models import (
    ManualCleaningDraftRecord,
    ManualIssueAuditEvent,
    ManualIssueRecord,
)
from .repository_contracts import (
    ConnectionFactory,
    DbApiConnection,
    DbApiCursor,
    ManualIssueDuplicateError,
    ManualIssuePreconditionError,
)
from .repository_memory import _scope_key
from .repository_postgres_reads import (
    _document,
    _issue,
    _PostgresManualIssueReadMixin,
    _resource_version,
)


def retire_reported_version(cursor, record):
    scope = (record.scope.organization_id, record.scope.project_id, record.scope.region_code)
    cursor.execute("""
        SELECT v.data_version_id, stream#>>'{package_binding,data,identity,rollout_id}'
        FROM dataset_registry.dataset_version_episode_revisions r
        CROSS JOIN LATERAL jsonb_array_elements(r.revision_document->'streams') stream
        JOIN episode_store.versions v ON v.data_version_id=stream#>>'{package_binding,data,data_version_id}'
            AND v.receipt_document->'data'=stream#>'{package_binding,data}'
        WHERE (r.organization_id,r.project_id,r.region_code,r.dataset_id,r.version_id,r.episode_id,r.revision_id)
            =(%s,%s,%s,%s,%s,%s,%s) AND stream->>'episode_stream_id'=%s
          AND (v.organization_id,v.project_id,v.region_code,v.dataset_id,v.episode_id)=
              (r.organization_id,r.project_id,r.region_code,r.dataset_id,r.episode_id)
          AND v.status='COMMITTED' FOR UPDATE OF v
    """, (*scope, record.dataset_id, record.origin_dataset_version_id, record.episode_id,
          record.episode_revision_id, record.episode_stream_id))
    binding = cursor.fetchall()
    if len(binding) != 1:
        raise problem(status=409, code="MANUAL_ISSUE_PACKAGE_UNBOUND", title="无法丢弃数据包",
                      detail="该上报未关联唯一的已入库数据包。")
    version, rollout = binding[0]
    cursor.execute("""
        UPDATE ingest.recording_episode_processing SET status='DISCARDED',updated_at=now()
        WHERE (organization_id,project_id,region_code,dataset_id)=(%s,%s,%s,%s)
          AND data_ref->>'data_version_id'=%s AND status='READY'
        RETURNING recording_id, annotation_task_id
    """, (*scope,record.dataset_id,version))
    processed = cursor.fetchone()
    cursor.execute("""
        UPDATE ingest.raw_source_episodes SET status='DISCARDED',updated_at=now()
        WHERE (organization_id,project_id,region_code)=(%s,%s,%s)
          AND data_ref->>'data_version_id'=%s AND status='READY'
    """, (*scope,version))
    cursor.execute("""
        INSERT INTO episode_store.qc_retired_versions
        (organization_id,project_id,region_code,dataset_id,episode_id,data_version_id,
         recording_id,annotation_task_id,report_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
    """, (*scope, record.dataset_id, record.episode_id, version,
          processed[0] if processed else rollout, processed[1] if processed else record.annotation_task_id, record.id))
    return version


class PostgresManualIssueRepository(_PostgresManualIssueReadMixin):
    """Scoped PostgreSQL store for manual issue reports, package discards, and drafts."""

    def __init__(self, connection_factory: ConnectionFactory) -> None:
        self._connection_factory = connection_factory

    @contextmanager
    def _db(self) -> Iterator[tuple[DbApiConnection, DbApiCursor]]:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            yield connection, cursor
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def create_issue(
        self, *, record: ManualIssueRecord, audit_event: ManualIssueAuditEvent
    ) -> ManualIssueRecord:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                INSERT INTO manual_cleaning.manual_issues (
                    organization_id, project_id, region_code, manual_issue_id, dataset_id,
                    origin_dataset_version_id, episode_id, episode_revision_id,
                    episode_stream_id, schema_snapshot_id, robot_model_version_id,
                    calibration_set_id, start_ns, end_ns, issue_type, severity, status,
                    note, assignee_id, assignee_display_name, version, resolution_version_id,
                    resolution_note, resolved_at, resolved_by_id, resolved_by_display_name,
                    issue_document, created_at, updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s
                ) ON CONFLICT DO NOTHING
                RETURNING manual_issue_id
                """,
                self._issue_values(record),
            )
            if cursor.fetchone() is None:
                raise ManualIssueDuplicateError
            self._insert_audit(cursor, audit_event)
            connection.commit()
            return record
    def discard_package(self, *, expected_etag, record, audit_event):
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                version = retire_reported_version(cursor, record)
                self._update_issue(cursor, expected_etag=expected_etag, record=record)
                self._insert_audit(cursor, audit_event.model_copy(update={
                    "details": {**audit_event.details, "data_version_id": version}}))
                self._discard_related_reports(cursor, record, audit_event, version)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _discard_related_reports(self, cursor, record, audit, version):
        from hc_data_platform.security.audit import canonical_hash
        from hc_data_platform.security.versioning import ResourceVersion

        cursor.execute("""
            SELECT i.issue_document FROM manual_cleaning.manual_issues i
            JOIN dataset_registry.dataset_version_episode_revisions r
              ON (r.organization_id,r.project_id,r.region_code,r.dataset_id,r.episode_id,r.version_id,r.revision_id)
                =(i.organization_id,i.project_id,i.region_code,i.dataset_id,i.episode_id,i.origin_dataset_version_id,i.episode_revision_id)
            WHERE (i.organization_id,i.project_id,i.region_code,i.dataset_id,i.episode_id)=(%s,%s,%s,%s,%s)
              AND i.status IN ('OPEN','IN_PROGRESS')
              AND EXISTS (SELECT FROM jsonb_array_elements(r.revision_document->'streams') stream
                  WHERE stream->>'episode_stream_id'=i.episode_stream_id
                    AND stream#>>'{package_binding,data,data_version_id}'=%s)
            ORDER BY i.manual_issue_id FOR UPDATE OF i
        """, (record.scope.organization_id, record.scope.project_id, record.scope.region_code,
              record.dataset_id, record.episode_id, version))
        for (document,) in cursor.fetchall():
            previous = _issue(document)
            updated = previous.model_copy(update={"status": "DISCARDED", "updated_at": record.updated_at,
                "etag": ResourceVersion(_resource_version(previous.etag) + 1).etag})
            self._update_issue(cursor, expected_etag=previous.etag, record=updated)
            self._insert_audit(cursor, audit.model_copy(update={"resource_id": previous.id,
                "before_hash": canonical_hash(previous.model_dump(mode="json")),
                "after_hash": canonical_hash(updated.model_dump(mode="json")),
                "details": {"data_version_id": version, "discarded_via_issue": record.id}}))

    def update_issue(
        self,
        *,
        expected_etag: str,
        record: ManualIssueRecord,
        audit_event: ManualIssueAuditEvent,
    ) -> None:
        with self._db() as (connection, cursor):
            self._update_issue(cursor, expected_etag=expected_etag, record=record)
            self._insert_audit(cursor, audit_event)
            connection.commit()
    def create_draft(
        self,
        *,
        expected_etag: str,
        next_issue: ManualIssueRecord,
        draft: ManualCleaningDraftRecord,
        audit_event: ManualIssueAuditEvent,
    ) -> None:
        with self._db() as (connection, cursor):
            self._update_issue(cursor, expected_etag=expected_etag, record=next_issue)
            cursor.execute(
                """
                INSERT INTO manual_cleaning.cleaning_workbench_drafts (
                    organization_id, project_id, region_code, draft_id, origin_type,
                    source_issue_id,
                    dataset_id, base_version_id, episode_id, base_revision_id,
                    selected_stream_id, selected_channel_path, start_ns, end_ns, status,
                    schema_snapshot_id, robot_model_version_id, calibration_set_id,
                    workbench_version, created_at, updated_at
                ) VALUES (
                    %s, %s, %s, %s, 'ISSUE_DERIVED', %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, 1, %s, %s
                )
                """,
                (
                    draft.scope.organization_id,
                    draft.scope.project_id,
                    draft.scope.region_code,
                    draft.draft_id,
                    draft.source_issue_id,
                    draft.dataset_id,
                    draft.base_version_id,
                    draft.episode_id,
                    draft.base_revision_id,
                    draft.selected_stream_id,
                    draft.selected_channel_path,
                    int(draft.start_ns),
                    int(draft.end_ns),
                    draft.status,
                    next_issue.schema_snapshot_id,
                    next_issue.robot_model_version_id,
                    next_issue.calibration_set_id,
                    draft.created_at,
                    draft.updated_at,
                ),
            )
            cursor.execute(
                """
                INSERT INTO manual_cleaning.cleaning_draft_edl_revisions (
                    organization_id, project_id, region_code, draft_id, edl_revision,
                    client_mutation_id, operation_hash, operations_document, actor_id,
                    created_at
                ) VALUES (%s, %s, %s, %s, 0, %s, %s, '[]'::jsonb, %s, %s)
                """,
                (
                    *_scope_key(draft.scope),
                    draft.draft_id,
                    f"system:manual-issue:{draft.source_issue_id}",
                    "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
                    audit_event.actor_id,
                    draft.created_at,
                ),
            )
            cursor.execute(
                """
                INSERT INTO manual_cleaning.manual_issue_draft_links (
                    organization_id, project_id, region_code, manual_issue_id, draft_id,
                    linked_at
                ) VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (*_scope_key(draft.scope), draft.source_issue_id, draft.draft_id, draft.created_at),
            )
            cursor.execute(
                """
                INSERT INTO manual_cleaning.cleaning_draft_ancestry (
                    organization_id, project_id, region_code, root_draft_id,
                    descendant_draft_id, lineage_depth, recorded_at
                ) VALUES (%s, %s, %s, %s, %s, 0, %s)
                """,
                (*_scope_key(draft.scope), draft.draft_id, draft.draft_id, draft.created_at),
            )
            self._insert_audit(cursor, audit_event)
            connection.commit()
    def append_audit(self, event: ManualIssueAuditEvent) -> None:
        with self._db() as (connection, cursor):
            self._insert_audit(cursor, event)
            connection.commit()
    @staticmethod
    def _issue_values(record: ManualIssueRecord) -> tuple[object, ...]:
        assignee = record.assignee
        resolved_by = record.resolved_by
        return (
            record.scope.organization_id,
            record.scope.project_id,
            record.scope.region_code,
            record.id,
            record.dataset_id,
            record.origin_dataset_version_id,
            record.episode_id,
            record.episode_revision_id,
            record.episode_stream_id,
            record.schema_snapshot_id,
            record.robot_model_version_id,
            record.calibration_set_id,
            int(record.start_ns),
            int(record.end_ns),
            record.issue_type,
            record.severity,
            record.status,
            record.note,
            None if assignee is None else assignee.id,
            None if assignee is None else assignee.display_name,
            _resource_version(record.etag),
            None if record.resolution_version is None else record.resolution_version.version_id,
            record.resolution_note,
            record.resolved_at,
            None if resolved_by is None else resolved_by.id,
            None if resolved_by is None else resolved_by.display_name,
            _document(record),
            record.created_at,
            record.updated_at,
        )

    @staticmethod
    def _update_issue(
        cursor: DbApiCursor, *, expected_etag: str, record: ManualIssueRecord
    ) -> None:
        assignee = record.assignee
        resolved_by = record.resolved_by
        cursor.execute(
            """
            UPDATE manual_cleaning.manual_issues
               SET severity = %s,
                   status = %s,
                   note = %s,
                   assignee_id = %s,
                   assignee_display_name = %s,
                   version = %s,
                   resolution_version_id = %s,
                   resolution_note = %s,
                   resolved_at = %s,
                   resolved_by_id = %s,
                   resolved_by_display_name = %s,
                   issue_document = %s::jsonb,
                   updated_at = %s
             WHERE organization_id = %s AND project_id = %s AND region_code = %s
               AND manual_issue_id = %s AND issue_document ->> 'etag' = %s
            RETURNING manual_issue_id
            """,
            (
                record.severity,
                record.status,
                record.note,
                None if assignee is None else assignee.id,
                None if assignee is None else assignee.display_name,
                _resource_version(record.etag),
                None if record.resolution_version is None else record.resolution_version.version_id,
                record.resolution_note,
                record.resolved_at,
                None if resolved_by is None else resolved_by.id,
                None if resolved_by is None else resolved_by.display_name,
                _document(record),
                record.updated_at,
                record.scope.organization_id,
                record.scope.project_id,
                record.scope.region_code,
                record.id,
                expected_etag,
            ),
        )
        if cursor.fetchone() is None:
            raise ManualIssuePreconditionError

    @staticmethod
    def _insert_audit(cursor: DbApiCursor, event: ManualIssueAuditEvent) -> None:
        cursor.execute(
            """
            INSERT INTO core.audit_events (
                audit_id, project_id, region_code, actor_id, action, resource_type,
                resource_id, request_id, before_hash, after_hash, details, occurred_at
            ) VALUES (%s, %s, %s, %s, %s, 'MANUAL_ISSUE', %s, %s, %s, %s, %s::jsonb, %s)
            """,
            (
                str(uuid4()),
                event.project_id,
                event.region_code,
                event.actor_id,
                event.action,
                event.resource_id,
                event.request_id,
                event.before_hash,
                event.after_hash,
                _document({"outcome": event.outcome, **(event.details or {})}),
                event.occurred_at,
            ),
        )

