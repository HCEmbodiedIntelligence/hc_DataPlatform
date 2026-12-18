"""Dataset, version, episode, and listing query mixin for PostgresDatasetPageRepository."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import AbstractContextManager
from datetime import datetime
from typing import cast

from ..models import (
    DatasetPageDetailFacts,
    DatasetPageEpisodeRecord,
    DatasetPageEpisodeRevision,
    DatasetPageEpisodeRevisionHistoryItem,
    DatasetPageRecord,
    DatasetPageScope,
    DatasetPageSourceProvenance,
    DatasetPageVersion,
    DatasetPageVersionCapacityFacts,
    DatasetPageVersionContentProjection,
    DatasetPageVersionSchemaSummary,
)
from .repository_contracts import (
    DatasetPageEpisodeFilters,
    DatasetPageEpisodeKey,
    DatasetPageFacetRow,
    DatasetPageFilters,
    DatasetPageRecordKey,
    DatasetPageSourceProvenanceFilters,
    DatasetPageSummaryCounts,
    DatasetPageVersionFilters,
    DbApiConnection,
    DbApiCursor,
    _capacity_facts,
    _content_projection,
    _decode_json,
    _detail_facts,
    _episode,
    _episode_revision,
    _episode_revision_history_item,
    _key,
    _record,
    _revision_key,
    _row,
    _schema_summary,
    _source_provenance,
    _version,
    _version_key,
)


class _PostgresDatasetQueryMixin:
    def _db(self) -> AbstractContextManager[tuple[DbApiConnection, DbApiCursor]]:
        raise NotImplementedError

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
        return _PostgresDatasetQueryMixin.read_working_version_ids(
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





