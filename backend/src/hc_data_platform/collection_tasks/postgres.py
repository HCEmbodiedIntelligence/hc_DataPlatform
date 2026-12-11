"""PostgreSQL repository for collection tasks and fact-based progress."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any, cast
from uuid import UUID, uuid4

from hc_data_platform.capture_schemes.references import SetTaskPlan
from hc_data_platform.core.context import current_request_context
from hc_data_platform.core.errors import problem
from hc_data_platform.dataset_registry.models import DatasetPageScope
from hc_data_platform.dataset_registry.repository import PostgresDatasetPageRepository
from hc_data_platform.security.audit import canonical_hash

from .dataset import ensure_task_dataset, task_upload_region
from .models import (
    CollectionTarget,
    CollectionTaskGovernance,
    CollectionTaskPackage,
    CollectionTaskPackageState,
    CollectionTaskRecord,
    CollectionTaskStatus,
    ProgressFacts,
    QcOutcome,
    dataset_id_for_collection_task,
)
from .repository import task_cancelled, task_closed, task_not_found, version_conflict


class PostgresCollectionTaskRepository:
    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._connection_factory = connection_factory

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

    def create(
        self, task: CollectionTaskRecord, *, capture_plan: SetTaskPlan | None = None
    ) -> CollectionTaskRecord:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                region = task_upload_region(
                    cursor, task, region_code=current_request_context().region_code
                )
                cursor.execute(
                    """
                    INSERT INTO collection_tasks.collection_tasks (
                        collection_task_id, organization_id, project_id, created_by,
                        dataset_id, task_code, name, task_type,
                        scenario, description, target_json, quality_threshold, governance_json,
                        status, version, create_fingerprint, created_at, updated_at,
                        upload_region_code, collection_description, upload_day_notes
                    ) VALUES (
                        %s, %s, %s, %s, %s,
                        lpad(nextval('collection_tasks.task_code_sequence')::text, 8, '0'),
                        %s, %s, %s, %s, %s::jsonb, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s::jsonb
                    )
                    ON CONFLICT (organization_id, project_id, collection_task_id) DO NOTHING
                    """,
                    (
                        task.collection_task_id,
                        task.organization_id,
                        task.project_id,
                        task.created_by,
                        task.dataset_id
                        or dataset_id_for_collection_task(
                            task.organization_id,
                            task.project_id,
                            task.collection_task_id,
                        ),
                        task.name,
                        task.type,
                        task.scenario,
                        task.description,
                        self._target_json(task.target),
                        task.quality_threshold,
                        self._governance_json(task.governance),
                        task.status.value,
                        task.version,
                        task.create_fingerprint,
                        task.created_at,
                        task.updated_at,
                        region,
                        task.collection_description,
                        json.dumps(task.upload_day_notes),
                    ),
                )
                inserted = cursor.rowcount == 1
                record = self._select_task(
                    cursor,
                    task.organization_id,
                    task.project_id,
                    task.collection_task_id,
                )
                if record is None:
                    raise task_not_found()
                if record.create_fingerprint != task.create_fingerprint:
                    raise problem(
                        status=409,
                        code="IDEMPOTENCY_KEY_REUSED",
                        title="Idempotency key reused",
                        detail="The create identity already exists with different content.",
                    )
                if inserted:
                    self._audit(cursor, action="collection_task.created", before=None, after=record)
                # Task creation is project-scoped. Its persisted upload Region
                # supplies the Dataset scope when the caller has no Region.
                ensure_task_dataset(cursor, record, region_code=region)
                if inserted and capture_plan is not None:
                    from hc_data_platform.capture_schemes.transactions import bind_task_plan

                    bind_task_plan(
                        connection,
                        (
                            task.organization_id,
                            task.project_id,
                            region,
                        ),
                        task.collection_task_id,
                        capture_plan,
                        task.created_by or current_request_context().subject_id or "task-service",
                    )
            connection.commit()
            return record
        except Exception:
            connection.rollback()
            raise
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

    def update(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
        changes: dict[str, object],
    ) -> CollectionTaskRecord:
        column_names = {
            "dataset_id": "dataset_id",
            "name": "name",
            "type": "task_type",
            "collection_description": "collection_description",
            "upload_day_notes": "upload_day_notes",
            "scenario": "scenario",
            "description": "description",
            "target": "target_json",
            "quality_threshold": "quality_threshold",
            "governance": "governance_json",
        }
        set_clauses: list[str] = []
        params: list[object] = []
        for field, value in changes.items():
            column = column_names[field]
            if field == "upload_day_notes":
                set_clauses.append("upload_day_notes = %s::jsonb")
                params.append(json.dumps(value))
            elif field == "target":
                set_clauses.append(f"{column} = %s::jsonb")
                params.append(self._target_json(value))
            elif field == "governance":
                set_clauses.append(f"{column} = %s::jsonb")
                params.append(self._governance_json(value))
            else:
                set_clauses.append(f"{column} = %s")
                params.append(value)
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                current = self._select_task(
                    cursor,
                    organization_id,
                    project_id,
                    collection_task_id,
                    for_update=True,
                )
                if current is None:
                    raise task_not_found()
                if current.status is CollectionTaskStatus.CLOSED:
                    raise task_closed()
                if current.status is CollectionTaskStatus.CANCELLED:
                    raise task_cancelled()
                if current.version != expected_version:
                    raise version_conflict(current.version)
                if changes.get("dataset_id", current.dataset_id) != current.dataset_id:
                    from hc_data_platform.capture_schemes.transactions import require_unbound_task

                    require_unbound_task(
                        connection, organization_id, project_id, collection_task_id
                    )
                cursor.execute(
                    f"""
                    UPDATE collection_tasks.collection_tasks
                    SET {", ".join(set_clauses)}, version = version + 1, updated_at = now()
                    WHERE organization_id = %s AND project_id = %s AND collection_task_id = %s
                    RETURNING {self._columns()}
                    """,
                    (*params, organization_id, project_id, collection_task_id),
                )
                updated = self._record(cursor.fetchone())
                self._audit(
                    cursor,
                    action="collection_task.updated",
                    before=current,
                    after=updated,
                )
            connection.commit()
            return updated
        except Exception as exc:
            connection.rollback()
            if getattr(
                exc, "sqlstate", None
            ) == "23514" and "COLLECTION_TASK_DATASET_REASSIGNMENT_BLOCKED" in str(exc):
                raise problem(
                    status=409,
                    code="COLLECTION_TASK_DATASET_REASSIGNMENT_BLOCKED",
                    title="Dataset assignment is locked",
                    detail=(
                        "This task received data while its Dataset assignment was "
                        "being changed. Reload the task and keep its current Dataset."
                    ),
                ) from exc
            raise
        finally:
            connection.close()

    def close(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
    ) -> CollectionTaskRecord:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                current = self._select_task(
                    cursor,
                    organization_id,
                    project_id,
                    collection_task_id,
                    for_update=True,
                )
                if current is None:
                    raise task_not_found()
                if current.status is CollectionTaskStatus.CLOSED:
                    connection.commit()
                    return current
                if current.status is CollectionTaskStatus.CANCELLED:
                    raise task_cancelled()
                if current.version != expected_version:
                    raise version_conflict(current.version)
                cursor.execute(
                    f"""
                    UPDATE collection_tasks.collection_tasks
                    SET status = 'CLOSED', version = version + 1, updated_at = now()
                    WHERE organization_id = %s AND project_id = %s AND collection_task_id = %s
                    RETURNING {self._columns()}
                    """,
                    (organization_id, project_id, collection_task_id),
                )
                closed = self._record(cursor.fetchone())
                self._audit(
                    cursor,
                    action="collection_task.closed",
                    before=current,
                    after=closed,
                )
                self._notify_lifecycle_transition(cursor, current, closed)
            connection.commit()
            return closed
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def cancel(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
    ) -> CollectionTaskRecord:
        return self._transition(
            organization_id=organization_id,
            project_id=project_id,
            collection_task_id=collection_task_id,
            expected_version=expected_version,
            target_status=CollectionTaskStatus.CANCELLED,
            action="collection_task.cancelled",
        )

    def reopen(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
    ) -> CollectionTaskRecord:
        return self._transition(
            organization_id=organization_id,
            project_id=project_id,
            collection_task_id=collection_task_id,
            expected_version=expected_version,
            target_status=CollectionTaskStatus.ACTIVE,
            action="collection_task.reopened",
        )

    def _transition(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
        target_status: CollectionTaskStatus,
        action: str,
    ) -> CollectionTaskRecord:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                current = self._select_task(
                    cursor,
                    organization_id,
                    project_id,
                    collection_task_id,
                    for_update=True,
                )
                if current is None:
                    raise task_not_found()
                if current.status is target_status:
                    connection.commit()
                    return current
                if target_status is CollectionTaskStatus.CANCELLED:
                    if current.status is CollectionTaskStatus.CLOSED:
                        raise task_closed()
                    if current.status is not CollectionTaskStatus.ACTIVE:
                        raise task_cancelled()
                elif target_status is CollectionTaskStatus.ACTIVE:
                    if current.status not in {
                        CollectionTaskStatus.CLOSED,
                        CollectionTaskStatus.CANCELLED,
                    }:
                        raise task_closed()
                else:
                    raise ValueError(
                        f"unsupported collection task transition target {target_status.value}"
                    )
                if current.version != expected_version:
                    raise version_conflict(current.version)
                cursor.execute(
                    f"""
                    UPDATE collection_tasks.collection_tasks
                    SET status = %s, version = version + 1, updated_at = now()
                    WHERE organization_id = %s AND project_id = %s AND collection_task_id = %s
                    RETURNING {self._columns()}
                    """,
                    (target_status.value, organization_id, project_id, collection_task_id),
                )
                updated = self._record(cursor.fetchone())
                self._audit(cursor, action=action, before=current, after=updated)
                self._notify_lifecycle_transition(cursor, current, updated)
            connection.commit()
            return updated
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def captures(self, organization_id, project_id, region_code, task_id=None):
        from .captures import read_captures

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
                from .capture_facts import combine_capture_facts
                from .captures import read_captures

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

    def packages(
        self,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        region_code: str,
        assigned_dataset_id: str,
    ) -> tuple[CollectionTaskPackage, ...]:
        """Return every committed package plus its workflow and Episode lineage."""

        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    WITH received AS (
                        SELECT DISTINCT object.data_package_id,
                               rollout.rollout_id, rollout.robot_id,
                               object.committed_at AS received_at,
                               rollout.updated_at
                          FROM ingest.collection_jobs job
                          JOIN ingest.rollouts rollout
                            ON rollout.organization_id = job.organization_id
                           AND rollout.project_id = job.project_id
                           AND rollout.collection_job_id = job.collection_job_id
                          JOIN ingest.rollout_objects object
                            ON object.organization_id = rollout.organization_id
                           AND object.project_id = rollout.project_id
                           AND object.rollout_id = rollout.rollout_id
                         WHERE job.organization_id = %s
                           AND job.project_id = %s
                           AND job.task_id = %s
                           AND job.region_code = %s
                           AND rollout.region_code = %s
                    ), publications AS MATERIALIZED (
                        SELECT DISTINCT ON (binding.rollout_id)
                               binding.rollout_id, revision.dataset_id, revision.version_id,
                               revision.episode_id, revision.revision_id,
                               version.created_at AS updated_at
                          FROM dataset_registry.dataset_version_episode_revisions revision
                          JOIN dataset_registry.dataset_versions version
                            ON version.organization_id = revision.organization_id
                           AND version.project_id = revision.project_id
                           AND version.region_code = revision.region_code
                           AND version.dataset_id = revision.dataset_id
                           AND version.version_id = revision.version_id
                          CROSS JOIN LATERAL jsonb_array_elements(
                              COALESCE(revision.revision_document -> 'streams', '[]'::jsonb)
                          ) stream
                          CROSS JOIN LATERAL (VALUES
                              (stream -> 'aligned_media_binding' ->> 'rollout_id'),
                              (stream -> 'data_binding' ->> 'rollout_id')
                          ) binding(rollout_id)
                          JOIN received ON received.rollout_id = binding.rollout_id
                         WHERE revision.organization_id = %s
                           AND revision.project_id = %s
                           AND revision.region_code = %s
                         ORDER BY binding.rollout_id, version.created_at DESC,
                                  revision.ordinal DESC
                    )
                    SELECT received.data_package_id, received.rollout_id,
                           received.robot_id, summary.status,
                           workflow.status, workflow.stage, workflow.error_code,
                           publication.dataset_id, publication.version_id,
                           publication.episode_id, publication.revision_id,
                           received.received_at,
                           greatest(
                               received.updated_at,
                               COALESCE(workflow.updated_at, received.updated_at),
                               COALESCE(publication.updated_at, received.updated_at)
                           ) AS updated_at
                      FROM received
                      LEFT JOIN quality_rollout_summaries summary
                        ON summary.organization_id = %s
                       AND summary.project_id = %s
                       AND summary.region_code = %s
                       AND summary.rollout_id = received.rollout_id
                      LEFT JOIN LATERAL (
                          SELECT job.status, job.stage, job.error_code, job.updated_at
                            FROM workflow.jobs job
                           WHERE job.organization_id = %s
                             AND job.project_id = %s
                             AND job.resource_id = received.rollout_id
                             AND job.job_type = 'IngestRolloutWorkflow'
                           ORDER BY job.updated_at DESC, job.job_id DESC
                           LIMIT 1
                      ) workflow ON true
                      LEFT JOIN publications publication
                        ON publication.rollout_id = received.rollout_id
                     ORDER BY received.received_at, received.data_package_id
                    """,
                    (
                        organization_id,
                        project_id,
                        collection_task_id,
                        region_code,
                        region_code,
                        organization_id,
                        project_id,
                        region_code,
                        organization_id,
                        project_id,
                        region_code,
                        organization_id,
                        project_id,
                    ),
                )
                rows = tuple(cursor.fetchall())
        finally:
            connection.close()

        items: list[CollectionTaskPackage] = []
        for row in rows:
            qc_outcome = None if row[3] is None else QcOutcome(str(row[3]))
            published_dataset_id = None if row[7] is None else str(row[7])
            if published_dataset_id is not None:
                state = (
                    CollectionTaskPackageState.PUBLISHED
                    if published_dataset_id == assigned_dataset_id
                    else CollectionTaskPackageState.DATASET_MISMATCH
                )
            elif qc_outcome is QcOutcome.RISK:
                state = CollectionTaskPackageState.QUALITY_RISK
            elif qc_outcome is QcOutcome.REJECT:
                state = CollectionTaskPackageState.QUALITY_REJECTED
            elif str(row[4] or "") == "CANCELLED":
                state = CollectionTaskPackageState.CANCELLED
            elif str(row[4] or "") in {"PENDING", "RUNNING"} and row[5] == "retry_wait":
                state = CollectionTaskPackageState.RETRY_PENDING
            elif str(row[4] or "") in {"TECHNICAL_FAILED", "FAILED"}:
                state = CollectionTaskPackageState.TECHNICAL_FAILED
            elif qc_outcome is None:
                state = CollectionTaskPackageState.PENDING_QC
            else:
                state = CollectionTaskPackageState.PROCESSING
            visualizable = state is CollectionTaskPackageState.PUBLISHED
            items.append(
                CollectionTaskPackage(
                    data_package_id=str(row[0]),
                    rollout_id=str(row[1]),
                    robot_id=str(row[2]),
                    state=state,
                    qc_outcome=qc_outcome,
                    workflow_status=None if row[4] is None else str(row[4]),
                    workflow_stage=None if row[5] is None else str(row[5]),
                    error_code=None if row[6] is None else str(row[6]),
                    dataset_id=published_dataset_id,
                    version_id=None if row[8] is None else str(row[8]),
                    episode_id=None if row[9] is None else str(row[9]),
                    revision_id=None if row[10] is None else str(row[10]),
                    visualizable=visualizable,
                    received_at=row[11],
                    updated_at=row[12],
                )
            )
        return tuple(items)

    @staticmethod
    def _columns() -> str:
        return (
            "collection_task_id, organization_id, project_id, created_by, dataset_id, "
            "task_code, name, "
            "task_type, scenario, "
            "description, target_json, quality_threshold, status, version, "
            "create_fingerprint, created_at, updated_at, collection_description, upload_day_notes, "
            "governance_json"
        )

    def _select_task(
        self,
        cursor: Any,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        *,
        for_update: bool = False,
    ) -> CollectionTaskRecord | None:
        suffix = " FOR UPDATE" if for_update else ""
        cursor.execute(
            f"""
            SELECT {self._columns()}
            FROM collection_tasks.collection_tasks
            WHERE organization_id = %s AND project_id = %s AND collection_task_id = %s{suffix}
            """,
            (organization_id, project_id, collection_task_id),
        )
        row = cursor.fetchone()
        return None if row is None else self._record(row)

    @staticmethod
    def _record(row: object) -> CollectionTaskRecord:
        values: tuple[object, ...] = tuple(row)  # type: ignore[arg-type]
        target = values[10]
        if isinstance(target, str):
            target = json.loads(target)
        return CollectionTaskRecord(
            collection_task_id=str(values[0]),
            organization_id=str(values[1]),
            project_id=str(values[2]),
            created_by=None if values[3] is None else str(values[3]),
            dataset_id=str(values[4]),
            task_code=str(values[5]),
            name=str(values[6]),
            type=str(values[7]),
            scenario=str(values[8]),
            description=str(values[9]),
            target=None if target is None else CollectionTarget.model_validate(target),
            quality_threshold=(None if values[11] is None else float(cast(float, values[11]))),
            status=CollectionTaskStatus(str(values[12])),
            version=cast(int, values[13]),
            create_fingerprint=str(values[14]),
            created_at=values[15],
            updated_at=values[16],
            collection_description=values[17],
            upload_day_notes=values[18],
            governance=(
                None
                if len(values) <= 19 or values[19] is None
                else CollectionTaskGovernance.model_validate(
                    json.loads(values[19]) if isinstance(values[19], str) else values[19]
                )
            ),
        )

    @staticmethod
    def _target_json(value: object) -> str | None:
        if value is None:
            return None
        if isinstance(value, CollectionTarget):
            payload = value.model_dump(mode="json")
        else:
            payload = CollectionTarget.model_validate(value).model_dump(mode="json")
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _governance_json(value: object) -> str | None:
        if value is None:
            return None
        if isinstance(value, CollectionTaskGovernance):
            payload = value.model_dump(mode="json")
        else:
            payload = CollectionTaskGovernance.model_validate(value).model_dump(mode="json")
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _notify_lifecycle_transition(
        cursor: Any,
        before: CollectionTaskRecord,
        after: CollectionTaskRecord,
    ) -> None:
        """Persist an owner notification with the status update, never as an outbox side effect.

        A task created by an older service or a non-account automation identity has no
        recipient.  It remains auditable, but cannot safely manufacture an inbox owner.
        Session-authenticated API creation supplies a UUID principal, and the unique
        recipient/event key makes an idempotent command incapable of duplicating an event.
        """

        if before.status is after.status or after.created_by is None:
            return
        try:
            recipient_id = UUID(after.created_by)
        except ValueError:
            return
        kind = {
            CollectionTaskStatus.CLOSED: "COLLECTION_TASK_CLOSED",
            CollectionTaskStatus.CANCELLED: "COLLECTION_TASK_CANCELLED",
            CollectionTaskStatus.ACTIVE: "COLLECTION_TASK_REOPENED",
        }[after.status]
        event_key = (
            f"collection-task:{after.collection_task_id}:{after.status.value.lower()}:"
            f"v{after.version}"
        )
        context = current_request_context()
        cursor.execute("SELECT set_config('app.subject_id', %s, true)", (str(recipient_id),))
        try:
            cursor.execute(
                """
                INSERT INTO access_control.account_notifications (
                    notification_id, recipient_id, kind, organization_id, project_id,
                    access_request_id, resource_type, resource_id, event_key, state
                ) VALUES (
                    %s::uuid, %s::uuid, %s, %s, %s,
                    NULL, 'COLLECTION_TASK', %s, %s, 'UNREAD'
                )
                ON CONFLICT (recipient_id, event_key) DO NOTHING
                """,
                (
                    str(uuid4()),
                    str(recipient_id),
                    kind,
                    after.organization_id,
                    after.project_id,
                    after.collection_task_id,
                    event_key,
                ),
            )
        except Exception:
            # The enclosing lifecycle transaction must roll back the status update,
            # audit row, and notification together.  Do not mask its root cause by
            # issuing another command against PostgreSQL's aborted transaction.
            raise
        else:
            cursor.execute(
                "SELECT set_config('app.subject_id', %s, true)",
                (context.subject_id or "",),
            )

    @staticmethod
    def _audit(
        cursor: Any,
        *,
        action: str,
        before: CollectionTaskRecord | None,
        after: CollectionTaskRecord,
    ) -> None:
        context = current_request_context()
        cursor.execute(
            """
            INSERT INTO core.audit_events (
                audit_id, project_id, region_code, actor_id, action, resource_type,
                resource_id, request_id, before_hash, after_hash, details, occurred_at
            ) VALUES (%s, %s, NULL, %s, %s, 'collection_task', %s, %s, %s, %s, '{}'::jsonb, now())
            """,
            (
                str(uuid4()),
                after.project_id,
                context.subject_id or "unknown",
                action,
                after.collection_task_id,
                context.request_id,
                None if before is None else canonical_hash(before.public().model_dump(mode="json")),
                canonical_hash(after.public().model_dump(mode="json")),
            ),
        )
