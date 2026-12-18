"""Read, progress, and package-inspection query mixin for PostgresCollectionTaskRepository."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any

from hc_data_platform.core.context import current_request_context
from hc_data_platform.dataset_registry.models import DatasetPageScope
from hc_data_platform.dataset_registry.repository import PostgresDatasetPageRepository

from ..models import (
    CollectionTaskRecord,
    CollectionTaskStatus,
    ProgressFacts,
    dataset_id_for_collection_task,
)
from ..repository import task_not_found


class _PostgresCollectionTaskQueryMixin:
    _connection_factory: Callable[[], Any]

    def _db(self) -> AbstractContextManager[tuple[Any, Any]]:
        raise NotImplementedError

    def is_dataset_assignable(self, organization_id: str, project_id: str, dataset_id: str) -> bool:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1
                          FROM dataset_registry.datasets
                         WHERE organization_id = %s AND project_id = %s
                           AND dataset_id = %s AND availability = 'ACTIVE'
                           AND (%s::text IS NULL OR region_code = %s)
                    )
                    """,
                    (
                        organization_id,
                        project_id,
                        dataset_id,
                        current_request_context().region_code,
                        current_request_context().region_code,
                    ),
                )
                row = cursor.fetchone()
                return bool(row and row[0])
        finally:
            connection.close()


    def list(
        self,
        *,
        organization_id: str,
        project_id: str,
        status: CollectionTaskStatus | None,
        limit: int,
        after: tuple[datetime, str] | None,
        q: str | None = None,
        notes: str | None = None,
    ) -> tuple[tuple[CollectionTaskRecord, ...], bool]:
        clauses = ["organization_id = %s", "project_id = %s"]
        params: list[object] = [organization_id, project_id]
        if status is not None:
            clauses.append("status = %s")
            params.append(status.value)
        q_needle = q.strip() if q and q.strip() else None
        if q_needle is not None:
            q_pattern = (
                "%"
                + q_needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                + "%"
            )
            clauses.append(r"(name ILIKE %s ESCAPE '\' OR task_code ILIKE %s ESCAPE '\')")
            params.extend((q_pattern, q_pattern))
        notes_needle = notes.strip() if notes and notes.strip() else None
        if notes_needle is not None:
            notes_pattern = (
                "%"
                + notes_needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                + "%"
            )
            clauses.append(
                r"(description ILIKE %s ESCAPE '\' "
                r"OR collection_description ILIKE %s ESCAPE '\' "
                r"OR EXISTS (SELECT 1 FROM jsonb_each_text("
                r"COALESCE(upload_day_notes, '{}'::jsonb)) AS note "
                r"WHERE note.value ILIKE %s ESCAPE '\'))"
            )
            params.extend((notes_pattern, notes_pattern, notes_pattern))
        if after is not None:
            clauses.append("(created_at, collection_task_id) < (%s, %s)")
            params.extend(after)
        params.append(limit + 1)
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT {self._columns()}
                    FROM collection_tasks.collection_tasks
                    WHERE {" AND ".join(clauses)}
                    ORDER BY created_at DESC, collection_task_id DESC
                    LIMIT %s
                    """,
                    tuple(params),
                )
                records = tuple(self._record(row) for row in cursor.fetchall())
        finally:
            connection.close()
        return records[:limit], len(records) > limit

    def get(
        self,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
    ) -> CollectionTaskRecord | None:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                return self._select_task(cursor, organization_id, project_id, collection_task_id)
        finally:
            connection.close()

    def captures(self, organization_id, project_id, region_code, task_id=None):
        from ..captures import read_captures

        with self._connection_factory() as connection, connection.cursor() as cursor:
            return read_captures(cursor, organization_id, project_id, region_code, task_id)

    def progress(
        self,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        region_code: str,
    ) -> ProgressFacts:
        batch = self.batch_progress(
            organization_id,
            project_id,
            (collection_task_id,),
            region_code,
        )
        entry = batch.get(collection_task_id)
        if entry is None:
            raise task_not_found()
        return entry[1]

    def batch_progress(
        self,
        organization_id: str,
        project_id: str,
        collection_task_ids: tuple[str, ...],
        region_code: str,
    ) -> dict[str, tuple[CollectionTaskRecord, ProgressFacts]]:
        if not collection_task_ids:
            return {}
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT {self._columns()}
                    FROM collection_tasks.collection_tasks
                    WHERE organization_id = %s
                      AND project_id = %s
                      AND collection_task_id = ANY(%s)
                    """,
                    (organization_id, project_id, list(collection_task_ids)),
                )
                tasks = [self._record(row) for row in cursor.fetchall()]
                if not tasks:
                    return {}
                dataset_by_task = {
                    t.collection_task_id: t.dataset_id
                    or dataset_id_for_collection_task(
                        organization_id, project_id, t.collection_task_id
                    )
                    for t in tasks
                }
                unique_datasets = sorted(set(dataset_by_task.values()))
                version_by_dataset = PostgresDatasetPageRepository.read_working_version_ids(
                    cursor,
                    scope=DatasetPageScope(
                        organization_id=organization_id,
                        project_id=project_id,
                        region_code=region_code,
                    ),
                    dataset_ids=unique_datasets,
                )
                target_tids = [t.collection_task_id for t in tasks]
                target_dids = [dataset_by_task[tid] for tid in target_tids]
                target_vids = [version_by_dataset.get(did) for did in target_dids]
                cursor.execute(
                    """
                    WITH targets AS (
                        SELECT * FROM unnest(%s::text[], %s::text[], %s::text[])
                            AS t(collection_task_id, dataset_id, version_id)
                    ), received AS (
                        SELECT DISTINCT job.task_id AS collection_task_id,
                                        rollout.project_id, rollout.region_code,
                                        rollout.rollout_id, object.data_package_id
                        FROM ingest.collection_jobs job
                        JOIN targets t ON t.collection_task_id = job.task_id
                        JOIN ingest.rollouts rollout
                          ON rollout.project_id = job.project_id
                         AND rollout.collection_job_id = job.collection_job_id
                        JOIN ingest.rollout_objects object
                          ON object.project_id = rollout.project_id
                         AND object.rollout_id = rollout.rollout_id
                        WHERE job.project_id = %s AND job.region_code = %s
                    ), counts AS (
                        SELECT received.collection_task_id,
                               count(*)::bigint AS received_count,
                               count(*) FILTER (WHERE summary.status = 'PASS')::bigint
                                   AS pass_count,
                               count(*) FILTER (WHERE summary.status = 'RISK')::bigint
                                   AS risk_count,
                               count(*) FILTER (WHERE summary.status = 'REJECT')::bigint
                                   AS reject_count
                        FROM received
                        LEFT JOIN quality_rollout_summaries summary
                          ON summary.project_id = received.project_id
                         AND summary.region_code = received.region_code
                         AND summary.rollout_id = received.rollout_id
                        GROUP BY received.collection_task_id
                    ), duration_rows AS (
                        SELECT t.collection_task_id,
                               episode.episode_id,
                               revision.revision_document ->> 'duration_ns' AS duration_ns
                        FROM targets t
                        JOIN dataset_registry.dataset_version_episodes episode
                          ON episode.organization_id = %s
                         AND episode.project_id = %s
                         AND episode.region_code = %s
                         AND episode.dataset_id = t.dataset_id
                         AND episode.version_id = t.version_id
                         AND episode.task = t.collection_task_id
                         AND episode.included
                         AND episode.change_type IS DISTINCT FROM 'DERIVED'
                        LEFT JOIN dataset_registry.dataset_version_episode_revisions revision
                          ON revision.organization_id = episode.organization_id
                         AND revision.project_id = episode.project_id
                         AND revision.region_code = episode.region_code
                         AND revision.dataset_id = episode.dataset_id
                         AND revision.version_id = episode.version_id
                         AND revision.episode_id = episode.episode_id
                         AND revision.revision_id = episode.revision_id
                        WHERE t.version_id IS NOT NULL
                    ), duration_facts AS (
                        SELECT collection_task_id,
                               sum(duration_ns::numeric) / 1000000000
                                   AS captured_duration_seconds,
                               count(duration_ns) AS duration_observed_package_count,
                               count(*) - count(duration_ns) AS duration_unknown_package_count
                        FROM duration_rows
                        GROUP BY collection_task_id
                    ), discoveries AS (
                        SELECT received.collection_task_id, discovery.preflight_json
                        FROM received
                        JOIN ingest.manifest_discoveries discovery
                          ON discovery.project_id = received.project_id
                         AND discovery.region_code = received.region_code
                         AND discovery.data_package_id = received.data_package_id
                    ), source_ids AS (
                        SELECT collection_task_id,
                               COALESCE(
                                   array_agg(DISTINCT source_id ORDER BY source_id),
                                   ARRAY[]::text[]
                               ) AS ids
                        FROM (
                            SELECT collection_task_id,
                                   preflight_json #>> '{identifiers,robot_id}' AS source_id
                            FROM discoveries
                            UNION
                            SELECT collection_task_id,
                                   preflight_json #>> '{identifiers,pico_instance_id}'
                                       AS source_id
                            FROM discoveries
                        ) sources
                        WHERE source_id IS NOT NULL AND source_id <> ''
                        GROUP BY collection_task_id
                    ), camera_ids AS (
                        SELECT collection_task_id,
                               COALESCE(
                                   array_agg(
                                       DISTINCT camera ->> 'camera_id'
                                       ORDER BY camera ->> 'camera_id'
                                   ),
                                   ARRAY[]::text[]
                               ) AS ids
                        FROM discoveries,
                             jsonb_array_elements(
                                 COALESCE(preflight_json #> '{discovery,cameras}', '[]'::jsonb)
                             ) camera
                        WHERE camera ->> 'camera_id' IS NOT NULL
                        GROUP BY collection_task_id
                    ), topic_names AS (
                        SELECT collection_task_id,
                               COALESCE(
                                   array_agg(
                                       DISTINCT topic ->> 'name' ORDER BY topic ->> 'name'
                                   ),
                                   ARRAY[]::text[]
                               ) AS names
                        FROM discoveries,
                             jsonb_array_elements(
                                 COALESCE(preflight_json #> '{discovery,topics}', '[]'::jsonb)
                             ) topic
                        WHERE topic ->> 'name' IS NOT NULL
                        GROUP BY collection_task_id
                    ), episode_durations AS (
                        SELECT collection_task_id,
                               episode_id,
                               max((duration_ns)::numeric) / 1000000000.0 AS duration_s
                        FROM duration_rows
                        WHERE duration_ns IS NOT NULL
                        GROUP BY collection_task_id, episode_id
                    ), latest_reviews AS (
                        SELECT DISTINCT ON (t.collection_task_id, r.episode_id)
                               t.collection_task_id,
                               r.episode_id,
                               r.document ->> 'decision' AS decision,
                               r.document -> 'reason_codes' AS reason_codes,
                               COALESCE(
                                   ed.duration_s,
                                   ((v.receipt_document -> 'data' ->> 'frame_count')::numeric / 30.0),
                                   0.0
                               ) AS duration_s
                        FROM targets t
                        JOIN episode_store.data_reviews r
                          ON r.organization_id = %s
                         AND r.project_id = %s
                         AND r.region_code = %s
                         AND r.dataset_id = t.dataset_id
                        LEFT JOIN episode_store.versions v
                          ON v.organization_id = r.organization_id
                         AND v.project_id = r.project_id
                         AND v.region_code = r.region_code
                         AND v.data_version_id = r.data_version_id
                        LEFT JOIN episode_durations ed
                          ON ed.collection_task_id = t.collection_task_id
                         AND ed.episode_id = r.episode_id
                        ORDER BY t.collection_task_id, r.episode_id, r.sequence DESC
                    ), review_facts AS (
                        SELECT collection_task_id,
                               count(*) FILTER (WHERE decision = 'APPROVED')::bigint
                                   AS manual_approved_count,
                               count(*) FILTER (WHERE decision = 'RETURNED')::bigint
                                   AS manual_returned_count,
                               COALESCE(
                                   sum(duration_s) FILTER (WHERE decision = 'APPROVED'),
                                   0.0
                               )::double precision AS manual_approved_duration_seconds
                        FROM latest_reviews
                        GROUP BY collection_task_id
                    ), reason_rows AS (
                        SELECT lr.collection_task_id,
                               code.value AS reason_code,
                               count(*)::bigint AS reason_count
                        FROM latest_reviews lr,
                             jsonb_array_elements_text(
                                 COALESCE(lr.reason_codes, '[]'::jsonb)
                             ) AS code(value)
                        GROUP BY lr.collection_task_id, code.value
                    ), reason_facts AS (
                        SELECT collection_task_id,
                               jsonb_object_agg(reason_code, reason_count) AS reason_code_counts
                        FROM reason_rows
                        GROUP BY collection_task_id
                    )
                    SELECT t.collection_task_id, now(),
                           COALESCE(c.received_count, 0), COALESCE(c.pass_count, 0),
                           COALESCE(c.risk_count, 0), COALESCE(c.reject_count, 0),
                           df.captured_duration_seconds,
                           COALESCE(df.duration_observed_package_count, 0),
                           COALESCE(df.duration_unknown_package_count, 0),
                           COALESCE(s.ids, ARRAY[]::text[]),
                           COALESCE(cam.ids, ARRAY[]::text[]),
                           COALESCE(tn.names, ARRAY[]::text[]),
                           COALESCE(rf.manual_approved_count, 0),
                           COALESCE(rf.manual_returned_count, 0),
                           COALESCE(rf.manual_approved_duration_seconds, 0.0),
                           COALESCE(rcf.reason_code_counts, '{}'::jsonb)
                    FROM targets t
                    LEFT JOIN counts c ON c.collection_task_id = t.collection_task_id
                    LEFT JOIN duration_facts df ON df.collection_task_id = t.collection_task_id
                    LEFT JOIN source_ids s ON s.collection_task_id = t.collection_task_id
                    LEFT JOIN camera_ids cam ON cam.collection_task_id = t.collection_task_id
                    LEFT JOIN topic_names tn ON tn.collection_task_id = t.collection_task_id
                    LEFT JOIN review_facts rf ON rf.collection_task_id = t.collection_task_id
                    LEFT JOIN reason_facts rcf ON rcf.collection_task_id = t.collection_task_id
                    """,
                    (
                        target_tids,
                        target_dids,
                        target_vids,
                        project_id,
                        region_code,
                        organization_id,
                        project_id,
                        region_code,
                        organization_id,
                        project_id,
                        region_code,
                    ),
                )
                rows_by_task = {str(row[0]): row for row in cursor.fetchall()}
                from ..capture_facts import combine_capture_facts
                from ..captures import read_captures

                all_captures = (
                    read_captures(
                        cursor,
                        organization_id,
                        project_id,
                        region_code,
                        collection_task_ids[0],
                    )
                    if len(collection_task_ids) == 1
                    else read_captures(
                        cursor,
                        organization_id,
                        project_id,
                        region_code,
                        task_ids=target_tids,
                    )
                )
                captures_by_task: dict[str, list[Any]] = {}
                for capture in all_captures:
                    captures_by_task.setdefault(capture.collection_task_id, []).append(capture)

                result: dict[str, tuple[CollectionTaskRecord, ProgressFacts]] = {}
                for task in tasks:
                    row = rows_by_task.get(task.collection_task_id)
                    if row is None:
                        continue
                    legacy = ProgressFacts(
                        as_of=row[1],
                        received_package_count=int(row[2]),
                        pass_count=int(row[3]),
                        risk_count=int(row[4]),
                        reject_count=int(row[5]),
                        captured_duration_seconds=None
                        if row[8] or row[6] is None
                        else float(row[6]),
                        duration_observed_package_count=int(row[7]),
                        duration_unknown_package_count=int(row[8]),
                        device_ids=tuple(map(str, row[9])),
                        camera_ids=tuple(map(str, row[10])),
                        topic_names=tuple(map(str, row[11])),
                        manual_approved_count=int(row[12]) if len(row) > 12 else 0,
                        manual_returned_count=int(row[13]) if len(row) > 13 else 0,
                        manual_approved_duration_seconds=float(row[14]) if len(row) > 14 else 0.0,
                        reason_code_counts=(
                            {str(k): int(v) for k, v in (row[15] or {}).items()}
                            if len(row) > 15
                            else {}
                        ),
                    )
                    task_captures = tuple(captures_by_task.get(task.collection_task_id, ()))
                    result[task.collection_task_id] = (
                        task,
                        combine_capture_facts(legacy, task_captures),
                    )
                return result
        finally:
            connection.close()

    def has_received_packages(
        self, organization_id: str, project_id: str, collection_task_id: str
    ) -> bool:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1
                          FROM ingest.collection_jobs job
                          JOIN ingest.rollouts rollout
                            ON rollout.organization_id = job.organization_id
                           AND rollout.project_id = job.project_id
                           AND rollout.collection_job_id = job.collection_job_id
                          JOIN ingest.rollout_objects object
                            ON object.organization_id = rollout.organization_id
                           AND object.project_id = rollout.project_id
                           AND object.rollout_id = rollout.rollout_id
                         WHERE job.organization_id = %s AND job.project_id = %s
                           AND job.task_id = %s
                    )
                    """,
                    (organization_id, project_id, collection_task_id),
                )
                row = cursor.fetchone()
                return bool(row and row[0])
        finally:
            connection.close()
