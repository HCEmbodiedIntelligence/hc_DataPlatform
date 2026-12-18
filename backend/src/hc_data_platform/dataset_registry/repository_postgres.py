"""PostgreSQL scoped persistence for P05 dataset-page projections."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

from hc_data_platform.security.versioning import ResourceVersion

from .internal.postgres_queries import _PostgresDatasetQueryMixin
from .internal.repository_contracts import (
    ConnectionFactory,
    DatasetPageAuditEvent,
    DatasetPageDuplicateError,
    DatasetPageFilters,
    DatasetPagePreconditionError,
    DbApiConnection,
    DbApiCursor,
    _async_job,
    _document,
    _manifest_entry,
    _operational_inventory,
    _record,
    _required_storage,
    _row,
    _schema_detail,
    _version_key,
)
from .models import (
    DatasetPageAsyncJob,
    DatasetPageEpisodeRecord,
    DatasetPageManifestEntry,
    DatasetPageOperationalInventoryItem,
    DatasetPageRecord,
    DatasetPageRequiredStorageItem,
    DatasetPageReturnedVersion,
    DatasetPageReviewDecision,
    DatasetPageReviewFinding,
    DatasetPageReviewingVersion,
    DatasetPageScope,
    DatasetPageVersion,
    DatasetPageVersionSchemaDetail,
)


class PostgresDatasetPageRepository(_PostgresDatasetQueryMixin):
    """Scoped PostgreSQL repository for P05 datasets, versions, episodes, and reviews."""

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

    def has_organization_project(self, *, organization_id: str, project_id: str) -> bool:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT 1
                  FROM registry.organization_projects
                 WHERE organization_id = %s AND project_id = %s
                """,
                (organization_id, project_id),
            )
            return cursor.fetchone() is not None











    def apply_review_approval(
        self,
        *,
        expected_version_etag: str,
        expected_dataset_etag: str,
        previous_version: DatasetPageReviewingVersion,
        next_version: DatasetPageReviewingVersion,
        next_record: DatasetPageRecord,
        decision: DatasetPageReviewDecision,
        job: DatasetPageAsyncJob,
        audit_event: DatasetPageAuditEvent,
    ) -> None:
        with self._db() as (connection, cursor):
            self._update_version(
                cursor,
                expected_etag=expected_version_etag,
                previous=previous_version,
                next_version=next_version,
            )
            self._update_record(cursor, expected_etag=expected_dataset_etag, record=next_record)
            self._insert_review_decision(
                cursor,
                scope=previous_version.scope,
                dataset_id=previous_version.dataset_id,
                version_id=previous_version.version_id,
                decision=decision,
            )
            self._insert_async_job(
                cursor,
                scope=previous_version.scope,
                dataset_id=previous_version.dataset_id,
                version_id=previous_version.version_id,
                job=job,
            )
            self._insert_audit(cursor, audit_event)
            connection.commit()

    def apply_review_return(
        self,
        *,
        expected_version_etag: str,
        expected_dataset_etag: str,
        previous_version: DatasetPageReviewingVersion,
        next_version: DatasetPageReturnedVersion,
        next_record: DatasetPageRecord,
        decision: DatasetPageReviewDecision,
        findings: tuple[DatasetPageReviewFinding, ...],
        successor_draft_id: str,
        supersedes_draft_id: str,
        episode_updates: tuple[DatasetPageEpisodeRecord, ...],
        audit_event: DatasetPageAuditEvent,
    ) -> None:
        scope = previous_version.scope
        with self._db() as (connection, cursor):
            self._update_version(
                cursor,
                expected_etag=expected_version_etag,
                previous=previous_version,
                next_version=next_version,
            )
            self._update_record(cursor, expected_etag=expected_dataset_etag, record=next_record)
            self._insert_review_decision(
                cursor,
                scope=scope,
                dataset_id=previous_version.dataset_id,
                version_id=previous_version.version_id,
                decision=decision,
            )
            for finding in findings:
                cursor.execute(
                    """
                    INSERT INTO dataset_registry.dataset_version_review_findings (
                        organization_id, project_id, region_code, dataset_id, version_id,
                        review_finding_id, review_decision_id, output_revision_id,
                        episode_stream_id, severity, created_at, finding_document
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb
                    )
                    """,
                    (
                        scope.organization_id,
                        scope.project_id,
                        scope.region_code,
                        previous_version.dataset_id,
                        previous_version.version_id,
                        finding.id,
                        decision.id,
                        finding.output_revision_id,
                        finding.episode_stream_id,
                        finding.severity,
                        finding.created_at,
                        _document(finding),
                    ),
                )
            cursor.execute(
                """
                INSERT INTO dataset_registry.dataset_version_successor_drafts (
                    organization_id, project_id, region_code, dataset_id, version_id,
                    successor_draft_id, supersedes_draft_id, review_decision_id, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    scope.organization_id,
                    scope.project_id,
                    scope.region_code,
                    previous_version.dataset_id,
                    previous_version.version_id,
                    successor_draft_id,
                    supersedes_draft_id,
                    decision.id,
                    decision.created_at,
                ),
            )
            for episode in episode_updates:
                cursor.execute(
                    """
                    UPDATE dataset_registry.dataset_version_episodes
                       SET review_status = %s,
                           review_finding_count = %s,
                           has_finding = %s,
                           episode_document = %s::jsonb
                     WHERE organization_id = %s
                       AND project_id = %s
                       AND region_code = %s
                       AND dataset_id = %s
                       AND version_id = %s
                       AND episode_id = %s
                    RETURNING episode_id
                    """,
                    (
                        episode.review_status,
                        int(episode.review_finding_count or "0"),
                        episode.has_finding,
                        _document(episode),
                        scope.organization_id,
                        scope.project_id,
                        scope.region_code,
                        previous_version.dataset_id,
                        previous_version.version_id,
                        episode.episode_id,
                    ),
                )
                if cursor.fetchone() is None:
                    raise DatasetPagePreconditionError
            self._insert_audit(cursor, audit_event)
            connection.commit()

    def create_async_job(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        job: DatasetPageAsyncJob,
        audit_event: DatasetPageAuditEvent,
    ) -> None:
        with self._db() as (connection, cursor):
            self._insert_async_job(
                cursor,
                scope=scope,
                dataset_id=dataset_id,
                version_id=version_id,
                job=job,
            )
            self._insert_audit(cursor, audit_event)
            connection.commit()

    def get_record(self, *, scope: DatasetPageScope, dataset_id: str) -> DatasetPageRecord | None:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT dataset_document
                  FROM dataset_registry.datasets
                 WHERE organization_id = %s
                   AND project_id = %s
                   AND region_code = %s
                   AND dataset_id = %s
                """,
                (scope.organization_id, scope.project_id, scope.region_code, dataset_id),
            )
            raw = cursor.fetchone()
            return None if raw is None else _record(_row(cursor, raw)["dataset_document"])

    def create_record(
        self, *, record: DatasetPageRecord, audit_event: DatasetPageAuditEvent
    ) -> DatasetPageRecord:
        with self._db() as (connection, cursor):
            metadata = record.metadata
            cursor.execute(
                """
                INSERT INTO dataset_registry.datasets (
                    organization_id, project_id, region_code, dataset_id, folder_path,
                    name, description,
                    labels, availability, owner_id, owner_display_name, robot_model_id, robot_id,
                    collection_task_id, task, scene, asset_state, storage_class, channels,
                    episode_count,
                    pending_review_version_count, returned_version_count, actionable_draft_count,
                    version, dataset_document, created_at, updated_at, activity_at
                ) VALUES (
                    %s, %s, %s, %s, %s::text[], %s, %s, %s::jsonb,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s::jsonb, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s
                ) ON CONFLICT DO NOTHING
                RETURNING dataset_id
                """,
                (
                    record.scope.organization_id,
                    record.scope.project_id,
                    record.scope.region_code,
                    record.dataset_id,
                    list(record.folder_path),
                    record.name,
                    record.description,
                    _document(list(record.labels)),
                    record.availability,
                    record.owner.id,
                    record.owner.display_name,
                    metadata.robot_model_id,
                    metadata.robot_id,
                    metadata.collection_task_id,
                    metadata.task,
                    metadata.scene,
                    metadata.asset_state,
                    metadata.storage_class,
                    _document(list(metadata.channels)),
                    int(record.episode_count),
                    int(record.pending_review_version_count),
                    int(record.returned_version_count),
                    int(record.actionable_draft_count),
                    ResourceVersion.from_etag(record.etag).value,
                    _document(record),
                    record.created_at,
                    record.updated_at,
                    record.activity_at,
                ),
            )
            if cursor.fetchone() is None:
                raise DatasetPageDuplicateError
            self._insert_audit(cursor, audit_event)
            connection.commit()
            return record

    def append_audit(self, event: DatasetPageAuditEvent) -> None:
        with self._db() as (connection, cursor):
            self._insert_audit(cursor, event)
            connection.commit()

    @staticmethod
    def _update_version(
        cursor: DbApiCursor,
        *,
        expected_etag: str,
        previous: DatasetPageReviewingVersion,
        next_version: DatasetPageVersion,
    ) -> None:
        cursor.execute(
            """
            UPDATE dataset_registry.dataset_versions
               SET version_kind = %s,
                   version_status = %s,
                   created_at = %s,
                   published_at = %s,
                   version_document = %s::jsonb
             WHERE organization_id = %s
               AND project_id = %s
               AND region_code = %s
               AND dataset_id = %s
               AND version_id = %s
               AND version_document ->> 'etag' = %s
            RETURNING version_id
            """,
            (
                next_version.kind,
                next_version.status,
                next_version.created_at,
                next_version.published_at if hasattr(next_version, "published_at") else None,
                _document(next_version),
                previous.scope.organization_id,
                previous.scope.project_id,
                previous.scope.region_code,
                previous.dataset_id,
                previous.version_id,
                expected_etag,
            ),
        )
        if cursor.fetchone() is None:
            raise DatasetPagePreconditionError

    @staticmethod
    def _update_record(
        cursor: DbApiCursor,
        *,
        expected_etag: str,
        record: DatasetPageRecord,
    ) -> None:
        cursor.execute(
            """
            UPDATE dataset_registry.datasets
               SET episode_count = %s,
                   pending_review_version_count = %s,
                   returned_version_count = %s,
                   actionable_draft_count = %s,
                   version = version + 1,
                   dataset_document = %s::jsonb,
                   updated_at = %s,
                   activity_at = %s
             WHERE organization_id = %s
               AND project_id = %s
               AND region_code = %s
               AND dataset_id = %s
               AND dataset_document ->> 'etag' = %s
            RETURNING dataset_id
            """,
            (
                int(record.episode_count),
                int(record.pending_review_version_count),
                int(record.returned_version_count),
                int(record.actionable_draft_count),
                _document(record),
                record.updated_at,
                record.activity_at,
                record.scope.organization_id,
                record.scope.project_id,
                record.scope.region_code,
                record.dataset_id,
                expected_etag,
            ),
        )
        if cursor.fetchone() is None:
            raise DatasetPagePreconditionError

    @staticmethod
    def _insert_review_decision(
        cursor: DbApiCursor,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        decision: DatasetPageReviewDecision,
    ) -> None:
        cursor.execute(
            """
            INSERT INTO dataset_registry.dataset_version_review_decisions (
                organization_id, project_id, region_code, dataset_id, version_id,
                review_decision_id, decision, created_at, decision_document
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            """,
            (
                scope.organization_id,
                scope.project_id,
                scope.region_code,
                dataset_id,
                version_id,
                decision.id,
                decision.decision,
                decision.created_at,
                _document(decision),
            ),
        )

    @staticmethod
    def _insert_async_job(
        cursor: DbApiCursor,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        job: DatasetPageAsyncJob,
    ) -> None:
        cursor.execute(
            """
            INSERT INTO dataset_registry.dataset_version_async_jobs (
                organization_id, project_id, region_code, dataset_id, version_id,
                job_id, job_type, job_status, resource_version, created_at, updated_at,
                job_document
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb
            )
            """,
            (
                scope.organization_id,
                scope.project_id,
                scope.region_code,
                dataset_id,
                version_id,
                job.job_id,
                job.job_type,
                job.status,
                int(job.resource_version),
                job.created_at,
                job.updated_at,
                _document(job),
            ),
        )

    @staticmethod
    def _insert_audit(cursor: DbApiCursor, event: DatasetPageAuditEvent) -> None:
        cursor.execute(
            """
            INSERT INTO core.audit_events (
                audit_id, project_id, region_code, actor_id, action, resource_type,
                resource_id, request_id, before_hash, after_hash, details, occurred_at
            ) VALUES (%s, %s, %s, %s, %s, 'DATASET', %s, %s, %s, %s, %s::jsonb, %s)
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

    @staticmethod
    def _records_where_clause(
        scope: DatasetPageScope, filters: DatasetPageFilters
    ) -> tuple[str, tuple[object, ...]]:
        where_sql = """
                 WHERE dataset.organization_id = %s
                   AND dataset.project_id = %s
                   AND dataset.region_code = %s
                   AND (
                        %s::text IS NULL
                        OR name ILIKE '%%' || %s || '%%'
                        OR dataset_id ILIKE '%%' || %s || '%%'
                   )
                   AND (
                        %s::text IS NULL
                        OR EXISTS (
                            SELECT 1
                              FROM jsonb_array_elements_text(dataset.labels) AS dataset_label(value)
                             WHERE STRPOS(LOWER(dataset_label.value), LOWER(%s)) > 0
                        )
                   )
                   AND (%s::text IS NULL OR robot_model_id = %s)
                   AND (%s::text IS NULL OR robot_id = %s)
                   AND (
                        %s::text IS NULL
                        OR dataset_registry.dataset_has_collection_task(
                            dataset.organization_id,
                            dataset.project_id,
                            dataset.dataset_id,
                            %s
                        )
                   )
                   AND (
                        %s::text IS NULL
                        OR STRPOS(LOWER(COALESCE(dataset.task, '')), LOWER(%s)) > 0
                        OR EXISTS (
                            SELECT 1
                              FROM dataset_registry.dataset_version_episodes AS episode
                             WHERE episode.organization_id = dataset.organization_id
                               AND episode.project_id = dataset.project_id
                               AND episode.region_code = dataset.region_code
                               AND episode.dataset_id = dataset.dataset_id
                               AND STRPOS(LOWER(COALESCE(episode.task, '')), LOWER(%s)) > 0
                        )
                   )
                   AND (%s::text IS NULL OR scene = %s)
                   AND (%s::text IS NULL OR asset_state = %s)
                   AND (
                        %s::text IS NULL
                        OR CASE %s
                            WHEN 'pendingReview' THEN pending_review_version_count > 0
                            WHEN 'returned' THEN returned_version_count > 0
                            WHEN 'actionableDraft' THEN actionable_draft_count > 0
                            ELSE FALSE
                           END
                   )
                   AND (%s::text IS NULL OR storage_class = %s)
                   AND (
                        cardinality(%s::text[]) = 0
                        OR CASE WHEN %s = 'all'
                            THEN channels @> %s::jsonb
                            ELSE channels ?| %s::text[]
                           END
                   )
                   AND (%s::date IS NULL OR created_at >= %s::date)
                   AND (
                        %s::date IS NULL
                        OR created_at < (%s::date + INTERVAL '1 day')
                   )
        """
        params: tuple[object, ...] = (
            scope.organization_id,
            scope.project_id,
            scope.region_code,
            filters.query,
            filters.query,
            filters.query,
            filters.tag,
            filters.tag,
            filters.robot_model_id,
            filters.robot_model_id,
            filters.robot_id,
            filters.robot_id,
            filters.collection_task_id,
            filters.collection_task_id,
            filters.task,
            filters.task,
            filters.task,
            filters.scene,
            filters.scene,
            filters.asset_state,
            filters.asset_state,
            filters.workflow_state,
            filters.workflow_state,
            filters.storage_class,
            filters.storage_class,
            list(filters.channels),
            filters.channel_match,
            json.dumps(list(filters.channels)),
            list(filters.channels),
            filters.created_from,
            filters.created_from,
            filters.created_to,
            filters.created_to,
        )
        return where_sql, params

    def schema_detail(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersionSchemaDetail | None:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT schema_document
                  FROM dataset_registry.dataset_version_schema_details
                 WHERE organization_id = %s
                   AND project_id = %s
                   AND region_code = %s
                   AND dataset_id = %s
                   AND version_id = %s
                """,
                (*_version_key(scope, dataset_id, version_id),),
            )
            raw = cursor.fetchone()
            return None if raw is None else _schema_detail(_row(cursor, raw)["schema_document"])

    def list_manifest_entries(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> tuple[DatasetPageManifestEntry, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT entry_document
                  FROM dataset_registry.dataset_version_manifest_entries
                 WHERE organization_id = %s
                   AND project_id = %s
                   AND region_code = %s
                   AND dataset_id = %s
                   AND version_id = %s
                """,
                (*_version_key(scope, dataset_id, version_id),),
            )
            return tuple(
                _manifest_entry(_row(cursor, raw)["entry_document"]) for raw in cursor.fetchall()
            )

    def list_required_storage(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> tuple[DatasetPageRequiredStorageItem, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT storage_document
                  FROM dataset_registry.dataset_version_required_storage
                 WHERE organization_id = %s
                   AND project_id = %s
                   AND region_code = %s
                   AND dataset_id = %s
                   AND version_id = %s
                """,
                (*_version_key(scope, dataset_id, version_id),),
            )
            return tuple(
                _required_storage(_row(cursor, raw)["storage_document"])
                for raw in cursor.fetchall()
            )

    def list_operational_inventory(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        operational_revision: str,
    ) -> tuple[DatasetPageOperationalInventoryItem, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT inventory_document
                  FROM dataset_registry.dataset_version_operational_inventory
                 WHERE organization_id = %s
                   AND project_id = %s
                   AND region_code = %s
                   AND dataset_id = %s
                   AND version_id = %s
                   AND operational_revision = %s
                """,
                (*_version_key(scope, dataset_id, version_id), operational_revision),
            )
            return tuple(
                _operational_inventory(_row(cursor, raw)["inventory_document"])
                for raw in cursor.fetchall()
            )

    def get_async_job(self, *, scope: DatasetPageScope, job_id: str) -> DatasetPageAsyncJob | None:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT job_document
                  FROM dataset_registry.dataset_version_async_jobs
                 WHERE organization_id = %s
                   AND project_id = %s
                   AND region_code = %s
                   AND job_id = %s
                """,
                (scope.organization_id, scope.project_id, scope.region_code, job_id),
            )
            raw = cursor.fetchone()
            return None if raw is None else _async_job(_row(cursor, raw)["job_document"])
