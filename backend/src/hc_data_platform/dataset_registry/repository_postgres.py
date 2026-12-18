"""PostgreSQL scoped persistence for P05 dataset-page projections."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import cast
from uuid import uuid4

from hc_data_platform.security.versioning import ResourceVersion

from .models import (
    DatasetPageAsyncJob,
    DatasetPageDetailFacts,
    DatasetPageEpisodeRecord,
    DatasetPageEpisodeRevision,
    DatasetPageEpisodeRevisionHistoryItem,
    DatasetPageManifestEntry,
    DatasetPageOperationalInventoryItem,
    DatasetPageRecord,
    DatasetPageRequiredStorageItem,
    DatasetPageReturnedVersion,
    DatasetPageReviewDecision,
    DatasetPageReviewFinding,
    DatasetPageReviewingVersion,
    DatasetPageScope,
    DatasetPageSourceProvenance,
    DatasetPageVersion,
    DatasetPageVersionCapacityFacts,
    DatasetPageVersionContentProjection,
    DatasetPageVersionSchemaDetail,
    DatasetPageVersionSchemaSummary,
)
from .repository import (
    ConnectionFactory,
    DatasetPageAuditEvent,
    DatasetPageDuplicateError,
    DatasetPageEpisodeFilters,
    DatasetPageEpisodeKey,
    DatasetPageFacetRow,
    DatasetPageFilters,
    DatasetPagePreconditionError,
    DatasetPageRecordKey,
    DatasetPageSourceProvenanceFilters,
    DatasetPageSummaryCounts,
    DatasetPageVersionFilters,
    DbApiConnection,
    DbApiCursor,
    _async_job,
    _capacity_facts,
    _content_projection,
    _decode_json,
    _detail_facts,
    _document,
    _episode,
    _episode_revision,
    _episode_revision_history_item,
    _key,
    _manifest_entry,
    _operational_inventory,
    _record,
    _required_storage,
    _revision_key,
    _row,
    _schema_detail,
    _schema_summary,
    _source_provenance,
    _version,
    _version_key,
)


class PostgresDatasetPageRepository:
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

    def content_projection(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersionContentProjection | None:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT content_document
                  FROM dataset_registry.dataset_version_content_projections
                 WHERE organization_id = %s
                   AND project_id = %s
                   AND region_code = %s
                   AND dataset_id = %s
                   AND version_id = %s
                """,
                (*_version_key(scope, dataset_id, version_id),),
            )
            raw = cursor.fetchone()
            return (
                None if raw is None else _content_projection(_row(cursor, raw)["content_document"])
            )

    def episode_revision(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str, revision_id: str
    ) -> DatasetPageEpisodeRevision | None:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT revision_document
                  FROM dataset_registry.dataset_version_episode_revisions
                 WHERE organization_id = %s
                   AND project_id = %s
                   AND region_code = %s
                   AND dataset_id = %s
                   AND version_id = %s
                   AND revision_id = %s
                """,
                (*_revision_key(scope, dataset_id, version_id, revision_id),),
            )
            raw = cursor.fetchone()
            return (
                None if raw is None else _episode_revision(_row(cursor, raw)["revision_document"])
            )

    def find_rollout_revisions(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str, rollout_id: str
    ) -> tuple[DatasetPageEpisodeRevision, ...]:
        # Return at most two matches: callers require uniqueness, never "first wins".
        with self._db() as (_, cursor):
            cursor.execute(
                """SELECT revision_document
                   FROM dataset_registry.dataset_version_episode_revisions
                   WHERE organization_id=%s AND project_id=%s AND region_code=%s
                     AND dataset_id=%s AND version_id=%s
                     AND EXISTS (
                         SELECT 1 FROM jsonb_array_elements(revision_document->'streams') AS stream
                         WHERE stream#>>'{package_binding,rollout_id}'=%s
                            OR stream#>>'{data_binding,rollout_id}'=%s
                            OR stream#>>'{aligned_media_binding,rollout_id}'=%s
                     ) ORDER BY revision_id LIMIT 2""",
                (*_version_key(scope, dataset_id, version_id), rollout_id, rollout_id, rollout_id),
            )
            return tuple(
                _episode_revision(_row(cursor, row)["revision_document"])
                for row in cursor.fetchall()
            )

    def list_episode_revisions(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> tuple[DatasetPageEpisodeRevision, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT revision_document
                  FROM dataset_registry.dataset_version_episode_revisions
                 WHERE organization_id = %s
                   AND project_id = %s
                   AND region_code = %s
                   AND dataset_id = %s
                   AND version_id = %s
                """,
                _version_key(scope, dataset_id, version_id),
            )
            return tuple(
                _episode_revision(_row(cursor, row)["revision_document"])
                for row in cursor.fetchall()
            )

    def list_episode_revision_history(
        self, *, scope: DatasetPageScope, dataset_id: str, episode_id: str
    ) -> tuple[DatasetPageEpisodeRevisionHistoryItem, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT version.version_document, revision.revision_document
                  FROM dataset_registry.dataset_version_episode_revisions AS revision
                  JOIN dataset_registry.dataset_version_episodes AS episode
                    ON episode.organization_id = revision.organization_id
                   AND episode.project_id = revision.project_id
                   AND episode.region_code = revision.region_code
                   AND episode.dataset_id = revision.dataset_id
                   AND episode.version_id = revision.version_id
                   AND episode.episode_id = revision.episode_id
                   AND episode.revision_id = revision.revision_id
                  JOIN dataset_registry.dataset_versions AS version
                    ON version.organization_id = revision.organization_id
                   AND version.project_id = revision.project_id
                   AND version.region_code = revision.region_code
                   AND version.dataset_id = revision.dataset_id
                   AND version.version_id = revision.version_id
                 WHERE revision.organization_id = %s
                   AND revision.project_id = %s
                   AND revision.region_code = %s
                   AND revision.dataset_id = %s
                   AND revision.episode_id = %s
                """,
                (*_key(scope, dataset_id), episode_id),
            )
            return tuple(
                _episode_revision_history_item(
                    _version(row["version_document"]),
                    _episode_revision(row["revision_document"]),
                )
                for raw in cursor.fetchall()
                for row in (_row(cursor, raw),)
            )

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

    def working_version_id(self, *, scope: DatasetPageScope, dataset_id: str) -> str | None:
        with self._db() as (_, cursor):
            return self.read_working_version_id(cursor, scope=scope, dataset_id=dataset_id)

    @staticmethod
    def read_working_version_ids(
        cursor: DbApiCursor,
        *,
        scope: DatasetPageScope,
        dataset_ids: Sequence[str],
    ) -> dict[str, str]:
        """Follow the active storage branch for multiple datasets in one query."""
        unique_datasets = list(dict.fromkeys(dataset_ids))
        if not unique_datasets:
            return {}
        cursor.execute(
            """WITH RECURSIVE target_datasets AS (
                SELECT unnest(%s::text[]) AS dataset_id
            ), active AS (
                SELECT c.organization_id,c.project_id,c.region_code,c.dataset_id,
                       c.collection_version_id,c.version,c.document,0 AS depth
                FROM episode_store.collection_heads h
                JOIN target_datasets td ON td.dataset_id=h.dataset_id
                JOIN episode_store.collections c
                  ON c.organization_id=h.organization_id AND c.project_id=h.project_id
                 AND c.region_code=h.region_code AND c.dataset_id=h.dataset_id
                 AND c.collection_version_id=h.collection_version_id
                WHERE h.organization_id=%s AND h.project_id=%s AND h.region_code=%s
                UNION ALL
                SELECT c.organization_id,c.project_id,c.region_code,c.dataset_id,
                       c.collection_version_id,c.version,c.document,a.depth+1
                FROM active a JOIN episode_store.collections c
                  ON c.organization_id=a.organization_id AND c.project_id=a.project_id
                 AND c.region_code=a.region_code AND c.dataset_id=a.dataset_id
                 AND c.collection_version_id=a.document->>'previous_collection_version_id'
                 AND c.version<a.version
                 WHERE NOT EXISTS (
                     SELECT 1 FROM dataset_registry.dataset_versions ready
                     WHERE (ready.organization_id,ready.project_id,
                            ready.region_code,ready.dataset_id)
                         =(a.organization_id,a.project_id,a.region_code,a.dataset_id)
                       AND ready.version_id='version_'||a.collection_version_id
                       AND ready.version_scope='INTERNAL' AND ready.version_status='READY'
                 )
            ), candidates AS (
                SELECT a.dataset_id,v.version_id,a.depth AS priority FROM active a
                JOIN dataset_registry.dataset_versions v
                  ON v.organization_id=a.organization_id AND v.project_id=a.project_id
                 AND v.region_code=a.region_code AND v.dataset_id=a.dataset_id
                 AND v.version_id='version_'||a.collection_version_id
                WHERE v.version_scope='INTERNAL' AND v.version_status='READY'
                UNION ALL
                SELECT d.dataset_id,v.version_id,2147483647 AS priority
                FROM lance_datasets d
                JOIN target_datasets td ON td.dataset_id=d.dataset_id
                JOIN dataset_registry.dataset_versions v
                  ON v.organization_id=d.organization_id AND v.project_id=d.project_id
                 AND v.dataset_id=d.dataset_id
                 AND v.version_id='version_lance_'||d.current_version::text
                WHERE v.organization_id=%s AND v.project_id=%s AND v.region_code=%s
                  AND v.version_scope='INTERNAL' AND v.version_status='READY'
            ) SELECT DISTINCT ON (dataset_id) dataset_id, version_id
              FROM candidates ORDER BY dataset_id, priority""",
            (
                unique_datasets,
                scope.organization_id,
                scope.project_id,
                scope.region_code,
                scope.organization_id,
                scope.project_id,
                scope.region_code,
            ),
        )
        return {str(row[0]): str(row[1]) for row in cursor.fetchall()}

    @staticmethod
    def read_working_version_id(
        cursor: DbApiCursor, *, scope: DatasetPageScope, dataset_id: str
    ) -> str | None:
        """Follow the active storage branch, including a partially projected head.

        Archived newer collections remain explicitly readable after rollback,
        but must not become the default merely because they have a later date.
        A pending product projection falls back to its last projected ancestor.
        """
        return PostgresDatasetPageRepository.read_working_version_ids(
            cursor, scope=scope, dataset_ids=(dataset_id,)
        ).get(dataset_id)

    def get_version(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersion | None:
        with self._db() as (_, cursor):
            cursor.execute(
                """SELECT version_document FROM dataset_registry.dataset_versions
                   WHERE organization_id=%s AND project_id=%s AND region_code=%s
                     AND dataset_id=%s AND version_id=%s""",
                _version_key(scope, dataset_id, version_id),
            )
            raw = cursor.fetchone()
            return None if raw is None else _version(_row(cursor, raw)["version_document"])

    def list_versions(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        filters: DatasetPageVersionFilters,
    ) -> tuple[DatasetPageVersion, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT version_document
                  FROM dataset_registry.dataset_versions
                 WHERE organization_id = %s
                   AND project_id = %s
                   AND region_code = %s
                   AND dataset_id = %s
                   AND (
                        %s::text IS NULL
                        OR version_id ILIKE '%%' || %s || '%%'
                        OR display_version ILIKE '%%' || %s || '%%'
                   )
                   AND (%s::text IS NULL OR version_kind = %s)
                   AND (%s::text IS NULL OR version_status = %s)
                   AND (%s OR version_scope = 'DATASET_RELEASE')
                """,
                (
                    scope.organization_id,
                    scope.project_id,
                    scope.region_code,
                    dataset_id,
                    filters.query,
                    filters.query,
                    filters.query,
                    filters.kind,
                    filters.kind,
                    filters.status,
                    filters.status,
                    filters.include_internal,
                ),
            )
            return tuple(
                _version(_row(cursor, raw)["version_document"]) for raw in cursor.fetchall()
            )

    def detail_facts(
        self, *, scope: DatasetPageScope, dataset_id: str
    ) -> DatasetPageDetailFacts | None:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT fact_document
                  FROM dataset_registry.dataset_detail_facts
                 WHERE organization_id = %s
                   AND project_id = %s
                   AND region_code = %s
                   AND dataset_id = %s
                """,
                (scope.organization_id, scope.project_id, scope.region_code, dataset_id),
            )
            raw = cursor.fetchone()
            return None if raw is None else _detail_facts(_row(cursor, raw)["fact_document"])

    def schema_summary(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersionSchemaSummary | None:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT schema_document
                  FROM dataset_registry.dataset_version_schema_summaries
                 WHERE organization_id = %s
                   AND project_id = %s
                   AND region_code = %s
                   AND dataset_id = %s
                   AND version_id = %s
                """,
                (
                    scope.organization_id,
                    scope.project_id,
                    scope.region_code,
                    dataset_id,
                    version_id,
                ),
            )
            raw = cursor.fetchone()
            return None if raw is None else _schema_summary(_row(cursor, raw)["schema_document"])

    def list_source_provenance(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        filters: DatasetPageSourceProvenanceFilters,
    ) -> tuple[DatasetPageSourceProvenance, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT provenance_document
                  FROM dataset_registry.dataset_version_source_provenance
                 WHERE organization_id = %s
                   AND project_id = %s
                   AND region_code = %s
                   AND dataset_id = %s
                   AND version_id = %s
                   AND (%s::text IS NULL OR source_id = %s)
                   AND (
                        %s::text IS NULL
                        OR provenance_id ILIKE '%%' || %s || '%%'
                        OR upload_id ILIKE '%%' || %s || '%%'
                        OR COALESCE(source_id, '') ILIKE '%%' || %s || '%%'
                        OR COALESCE(source_display_name, '') ILIKE '%%' || %s || '%%'
                        OR source_manifest_id ILIKE '%%' || %s || '%%'
                   )
                """,
                (
                    scope.organization_id,
                    scope.project_id,
                    scope.region_code,
                    dataset_id,
                    version_id,
                    filters.source_id,
                    filters.source_id,
                    filters.query,
                    filters.query,
                    filters.query,
                    filters.query,
                    filters.query,
                    filters.query,
                ),
            )
            return tuple(
                _source_provenance(_row(cursor, raw)["provenance_document"])
                for raw in cursor.fetchall()
            )

    def capacity_facts(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersionCapacityFacts | None:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT capacity_document
                  FROM dataset_registry.dataset_version_capacity_facts
                 WHERE organization_id = %s
                   AND project_id = %s
                   AND region_code = %s
                   AND dataset_id = %s
                   AND version_id = %s
                """,
                (
                    scope.organization_id,
                    scope.project_id,
                    scope.region_code,
                    dataset_id,
                    version_id,
                ),
            )
            raw = cursor.fetchone()
            return None if raw is None else _capacity_facts(_row(cursor, raw)["capacity_document"])

    @staticmethod
    def _episodes_where_clause(
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        filters: DatasetPageEpisodeFilters,
    ) -> tuple[str, tuple[object, ...]]:
        where_sql = """
                 WHERE organization_id = %s
                   AND project_id = %s
                   AND region_code = %s
                   AND dataset_id = %s
                   AND version_id = %s
                   AND (
                        %s::text IS NULL
                        OR episode_id ILIKE '%%' || %s || '%%'
                        OR COALESCE(task, '') ILIKE '%%' || %s || '%%'
                        OR COALESCE(robot_id, '') ILIKE '%%' || %s || '%%'
                   )
                   AND (%s::text IS NULL OR strpos(lower(COALESCE(task, '')), lower(%s)) > 0)
                   AND (%s::text IS NULL OR robot_id = %s)
                   AND (%s::text IS NULL OR success_state = %s)
                   AND (%s::timestamptz IS NULL OR started_at >= %s::timestamptz)
                   AND (%s::timestamptz IS NULL OR started_at <= %s::timestamptz)
                   AND (%s::boolean IS NULL OR included = %s)
                   AND (cardinality(%s::text[]) = 0 OR review_status = ANY(%s::text[]))
                   AND (%s::boolean IS NULL OR has_finding = %s)
                   AND (cardinality(%s::text[]) = 0 OR change_type = ANY(%s::text[]))
        """
        params: tuple[object, ...] = (
            scope.organization_id,
            scope.project_id,
            scope.region_code,
            dataset_id,
            version_id,
            filters.query,
            filters.query,
            filters.query,
            filters.query,
            filters.task,
            filters.task,
            filters.robot_id,
            filters.robot_id,
            filters.success_state,
            filters.success_state,
            filters.started_from,
            filters.started_from,
            filters.started_to,
            filters.started_to,
            filters.included,
            filters.included,
            list(filters.review_statuses),
            list(filters.review_statuses),
            filters.has_finding,
            filters.has_finding,
            list(filters.change_types),
            list(filters.change_types),
        )
        return where_sql, params

    def list_episodes(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        filters: DatasetPageEpisodeFilters,
    ) -> tuple[DatasetPageEpisodeRecord, ...]:
        where_sql, params = self._episodes_where_clause(scope, dataset_id, version_id, filters)
        with self._db() as (_, cursor):
            cursor.execute(
                (
                    "SELECT episode_document\n"
                    "  FROM dataset_registry.dataset_version_episodes\n"
                    f"{where_sql}"
                ),
                params,
            )
            return tuple(
                _episode(_row(cursor, raw)["episode_document"]) for raw in cursor.fetchall()
            )

    def list_episode_keys(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        filters: DatasetPageEpisodeFilters,
    ) -> tuple[DatasetPageEpisodeKey, ...]:
        where_sql, params = self._episodes_where_clause(scope, dataset_id, version_id, filters)
        with self._db() as (_, cursor):
            cursor.execute(
                f"""
                SELECT episode_id, revision_id, ordinal, started_at_ns::text AS started_at_ns
                  FROM dataset_registry.dataset_version_episodes
                {where_sql}
                """,
                params,
            )
            keys: list[DatasetPageEpisodeKey] = []
            for raw in cursor.fetchall():
                row = _row(cursor, raw)
                keys.append(
                    DatasetPageEpisodeKey(
                        episode_id=str(row["episode_id"]),
                        revision_id=str(row["revision_id"]),
                        ordinal=int(cast(int | str, row["ordinal"])),
                        started_at_ns=str(row["started_at_ns"]),
                    )
                )
            return tuple(keys)

    def get_episodes_by_ids(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        episode_ids: Sequence[str],
    ) -> dict[str, DatasetPageEpisodeRecord]:
        if not episode_ids:
            return {}
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT episode_id, episode_document
                  FROM dataset_registry.dataset_version_episodes
                 WHERE organization_id = %s
                   AND project_id = %s
                   AND region_code = %s
                   AND dataset_id = %s
                   AND version_id = %s
                   AND episode_id = ANY(%s)
                """,
                (
                    scope.organization_id,
                    scope.project_id,
                    scope.region_code,
                    dataset_id,
                    version_id,
                    list(episode_ids),
                ),
            )
            return {
                str(row["episode_id"]): _episode(row["episode_document"])
                for raw in cursor.fetchall()
                for row in (_row(cursor, raw),)
            }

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

    def list_records(
        self, *, scope: DatasetPageScope, filters: DatasetPageFilters
    ) -> tuple[DatasetPageRecord, ...]:
        where_sql, params = self._records_where_clause(scope, filters)
        with self._db() as (_, cursor):
            cursor.execute(
                f"""
                SELECT dataset.dataset_document
                  FROM dataset_registry.datasets AS dataset
                {where_sql}
                """,
                params,
            )
            return tuple(
                _record(_row(cursor, raw)["dataset_document"]) for raw in cursor.fetchall()
            )

    def summarize_records(
        self, *, scope: DatasetPageScope, filters: DatasetPageFilters
    ) -> DatasetPageSummaryCounts:
        where_sql, params = self._records_where_clause(scope, filters)
        with self._db() as (_, cursor):
            cursor.execute(
                f"""
                SELECT COUNT(*) AS dataset_count,
                       COALESCE(SUM(dataset.episode_count), 0) AS episode_count,
                       COALESCE(
                           SUM(dataset.pending_review_version_count), 0
                       ) AS pending_review_version_count,
                       COALESCE(SUM(dataset.returned_version_count), 0) AS returned_version_count,
                       COALESCE(SUM(dataset.actionable_draft_count), 0) AS actionable_draft_count
                  FROM dataset_registry.datasets AS dataset
                {where_sql}
                """,
                params,
            )
            raw = cursor.fetchone()
            if raw is None:
                return DatasetPageSummaryCounts(0, 0, 0, 0, 0)
            row = _row(cursor, raw)
            return DatasetPageSummaryCounts(
                dataset_count=int(cast(int | str, row["dataset_count"])),
                episode_count=int(cast(int | str, row["episode_count"])),
                pending_review_version_count=int(
                    cast(int | str, row["pending_review_version_count"])
                ),
                returned_version_count=int(cast(int | str, row["returned_version_count"])),
                actionable_draft_count=int(cast(int | str, row["actionable_draft_count"])),
            )

    def list_facet_rows(
        self, *, scope: DatasetPageScope, filters: DatasetPageFilters
    ) -> tuple[DatasetPageFacetRow, ...]:
        where_sql, params = self._records_where_clause(scope, filters)
        with self._db() as (_, cursor):
            cursor.execute(
                f"""
                SELECT dataset.robot_id,
                       dataset.robot_model_id,
                       dataset.task,
                       dataset.labels,
                       dataset.scene,
                       dataset.asset_state,
                       dataset.storage_class,
                       dataset.channels
                  FROM dataset_registry.datasets AS dataset
                {where_sql}
                """,
                params,
            )
            rows: list[DatasetPageFacetRow] = []
            for raw in cursor.fetchall():
                row = _row(cursor, raw)
                labels_raw = _decode_json(row["labels"])
                channels_raw = _decode_json(row["channels"])
                rows.append(
                    DatasetPageFacetRow(
                        robot_id=cast(str | None, row["robot_id"]),
                        robot_model_id=cast(str | None, row["robot_model_id"]),
                        task=cast(str | None, row["task"]),
                        labels=tuple(str(v) for v in labels_raw)
                        if isinstance(labels_raw, list | tuple)
                        else (),
                        scene=cast(str | None, row["scene"]),
                        asset_state=str(row["asset_state"]),
                        storage_class=str(row["storage_class"]),
                        channels=tuple(str(v) for v in channels_raw)
                        if isinstance(channels_raw, list | tuple)
                        else (),
                    )
                )
            return tuple(rows)

    def list_record_keys(
        self, *, scope: DatasetPageScope, filters: DatasetPageFilters
    ) -> tuple[DatasetPageRecordKey, ...]:
        where_sql, params = self._records_where_clause(scope, filters)
        with self._db() as (_, cursor):
            cursor.execute(
                f"""
                SELECT dataset.dataset_id,
                       dataset.dataset_document ->> 'etag' AS etag,
                       dataset.name,
                       dataset.created_at,
                       dataset.activity_at
                  FROM dataset_registry.datasets AS dataset
                {where_sql}
                """,
                params,
            )
            return tuple(
                DatasetPageRecordKey(
                    dataset_id=str(row["dataset_id"]),
                    etag=str(row["etag"]),
                    name=str(row["name"]),
                    created_at=cast(datetime, row["created_at"]),
                    activity_at=cast(datetime, row["activity_at"]),
                )
                for raw in cursor.fetchall()
                for row in (_row(cursor, raw),)
            )

    def get_records_by_ids(
        self, *, scope: DatasetPageScope, dataset_ids: Sequence[str]
    ) -> dict[str, DatasetPageRecord]:
        if not dataset_ids:
            return {}
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT dataset.dataset_id, dataset.dataset_document
                  FROM dataset_registry.datasets AS dataset
                 WHERE dataset.organization_id = %s
                   AND dataset.project_id = %s
                   AND dataset.region_code = %s
                   AND dataset.dataset_id = ANY(%s)
                """,
                (
                    scope.organization_id,
                    scope.project_id,
                    scope.region_code,
                    list(dataset_ids),
                ),
            )
            return {
                str(row["dataset_id"]): _record(row["dataset_document"])
                for raw in cursor.fetchall()
                for row in (_row(cursor, raw),)
            }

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
