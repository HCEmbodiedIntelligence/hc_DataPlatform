"""Task, revision thread, and CAS transition operations for PostgresAnnotationRepository."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from uuid import uuid4

from ..models import (
    AnnotationReview,
    AnnotationRevisionThread,
    AnnotationStatus,
    AnnotationTask,
    ReviewDecision,
    RevisionOrigin,
    SubmissionKind,
)
from ..ports import AnnotationAggregate
from ..repository import validate_aggregate
from ..task_labels import scheme_tag_names
from .postgres_contracts import (
    _TASK_COLUMNS,
    ConnectionFactory,
    DbApiConnection,
    DbApiCursor,
    _as_int,
    _row,
    _rows,
    data_ref_json,
    require_repository_scope,
)
from .postgres_tasks_io import _PostgresAnnotationTasksIOMixin
from .errors import AnnotationConflictError
from .queue_sql import CURRENT_SUBMISSION_KIND, CURRENT_TAG_LABELS, build_queue_page_ctes


class _PostgresAnnotationTasksMixin(_PostgresAnnotationTasksIOMixin):
    _connection_factory: ConnectionFactory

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

    def create(self, aggregate: AnnotationAggregate) -> AnnotationAggregate:
        validate_aggregate(aggregate)
        if len(aggregate.revisions) != 1 or aggregate.task.current_revision != 0:
            raise ValueError("task creation requires only immutable revision zero")
        task = aggregate.task
        with self._db() as (connection, cursor):
            require_repository_scope(
                cursor,
                project_id=task.project_id,
                region_code=task.region_code,
                organization_id=task.data_ref.identity.organization_id if task.data_ref else None,
            )
            cursor.execute(
                """
                INSERT INTO annotation.annotation_tasks (
                    task_id, project_id, region_code, dataset_id, dataset_version, rollout_id,
                    assignee_id, base_lance_version, base_step_count,
                    tag_schema_id, tag_schema_version,
                    task_kind, creation_source, source_workflow_id,
                    current_revision, state_version, status,
                    submitted_revision, submitted_by, current_submission_id, approved_revision,
                    approved_review_id, etag, created_at, updated_at, data_ref
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s::jsonb
                )
                ON CONFLICT DO NOTHING
                RETURNING task_id
                """,
                (
                    task.task_id,
                    task.project_id,
                    task.region_code,
                    task.dataset_id,
                    task.dataset_version,
                    task.rollout_id,
                    task.assignee_id,
                    task.base_lance_version,
                    task.base_step_count,
                    task.tag_schema_id,
                    task.tag_schema_version,
                    task.task_kind.value,
                    task.creation_source.value,
                    task.source_workflow_id,
                    task.current_revision,
                    task.state_version,
                    task.status.value,
                    task.submitted_revision,
                    task.submitted_by,
                    task.current_submission_id,
                    task.approved_revision,
                    task.approved_review_id,
                    task.etag,
                    task.created_at,
                    task.updated_at,
                    data_ref_json(task.data_ref),
                ),
            )
            inserted = cursor.fetchone() is not None
            if inserted:
                self._insert_revision(cursor, aggregate.revisions[0])
            connection.commit()

        existing = self.get(task.task_id)
        if existing is None:
            existing = self.find_by_rollout(project_id=task.project_id, rollout_id=task.rollout_id)
        if existing is None:
            raise RuntimeError("PostgreSQL did not return the created annotation task")
        return existing

    def get(self, task_id: str) -> AnnotationAggregate | None:
        return self._load_one(
            f"""
            SELECT {_TASK_COLUMNS}, {CURRENT_TAG_LABELS}, {CURRENT_SUBMISSION_KIND}
            FROM annotation.annotation_tasks a
            WHERE task_id = %s
              AND project_id = NULLIF(current_setting('app.project_id', true), '')
              AND organization_id = NULLIF(
                      current_setting('app.organization_id', true), ''
                  )
              AND region_code = NULLIF(current_setting('app.region_code', true), '')
            """,
            (task_id,),
        )

    def get_task(self, task_id: str) -> AnnotationTask | None:
        with self._db() as (_, cursor):
            cursor.execute(
                f"""
                SELECT {_TASK_COLUMNS}, {CURRENT_TAG_LABELS}, {CURRENT_SUBMISSION_KIND}
                FROM annotation.annotation_tasks a
                WHERE task_id = %s
                  AND project_id = NULLIF(current_setting('app.project_id', true), '')
                  AND organization_id = NULLIF(
                          current_setting('app.organization_id', true), ''
                      )
                  AND region_code = NULLIF(current_setting('app.region_code', true), '')
                """,
                (task_id,),
            )
            raw = cursor.fetchone()
            if raw is None:
                return None
            task = self._task_from_row(_row(cursor, raw))
            require_repository_scope(
                cursor,
                project_id=task.project_id,
                region_code=task.region_code,
            )
            return task.model_copy(update={"allowed_tags": scheme_tag_names(cursor, task)})

    def find_by_rollout(self, *, project_id: str, rollout_id: str) -> AnnotationAggregate | None:
        return self._load_one(
            f"""
            SELECT {_TASK_COLUMNS}, {CURRENT_TAG_LABELS}, {CURRENT_SUBMISSION_KIND}
            FROM annotation.annotation_tasks a
            WHERE project_id = %s AND rollout_id = %s
              AND project_id = NULLIF(current_setting('app.project_id', true), '')
              AND organization_id = NULLIF(
                      current_setting('app.organization_id', true), ''
                  )
              AND region_code = NULLIF(current_setting('app.region_code', true), '')
            """,
            (project_id, rollout_id),
        )

    def list_for_project(self, project_id: str) -> tuple[AnnotationAggregate, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                f"""
                    SELECT {_TASK_COLUMNS}, {CURRENT_TAG_LABELS}, {CURRENT_SUBMISSION_KIND}
                    FROM annotation.annotation_tasks a
                    WHERE project_id = %s
                      AND project_id = NULLIF(current_setting('app.project_id', true), '')
                      AND organization_id = NULLIF(
                          current_setting('app.organization_id', true), ''
                      )
                      AND region_code = NULLIF(current_setting('app.region_code', true), '')
                    ORDER BY updated_at DESC, task_id DESC
                    """,
                (project_id,),
            )
            tasks = tuple(self._task_from_row(row) for row in _rows(cursor, cursor.fetchall()))
            return tuple(self._load_related_with_cursor(cursor, task) for task in tasks)

    def list_task_rows(
        self,
        project_id: str,
        status: AnnotationStatus | None = None,
        *,
        assignee_id: str | None = None,
        collection_task_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[AnnotationTask, ...]:
        columns = ", ".join(f"a.{name.strip()}" for name in _TASK_COLUMNS.split(","))
        state = status.value if status else None
        params: list[object] = [project_id, state, state, assignee_id, assignee_id]
        if collection_task_id is not None:
            params.append(collection_task_id)
        limit_clauses: list[str] = []
        if limit is not None:
            limit_clauses.append("LIMIT %s")
            params.append(limit)
        if offset > 0:
            limit_clauses.append("OFFSET %s")
            params.append(offset)
        page_ctes = build_queue_page_ctes(
            columns=f"{columns}, {CURRENT_SUBMISSION_KIND}",
            predicate=(
                "a.project_id = %s "
                "AND (%s::text IS NULL OR a.status = %s) "
                "AND (%s::text IS NULL OR a.assignee_id = %s)"
            ),
            has_collection_task_filter=collection_task_id is not None,
            limit_offset=" ".join(limit_clauses),
        )
        query = f"""
            {page_ctes}, page_scope AS NOT MATERIALIZED (
                SELECT NULLIF(current_setting('app.organization_id', true), '') AS organization_id,
                       NULLIF(current_setting('app.project_id', true), '') AS project_id,
                       NULLIF(current_setting('app.region_code', true), '') AS region_code
            ), page_tag_labels AS MATERIALIZED (
                SELECT rev.task_id,
                       rev.revision,
                       array_agg(
                           DISTINCT resolved.label COLLATE "C"
                           ORDER BY resolved.label COLLATE "C"
                       ) FILTER (WHERE resolved.label IS NOT NULL) AS current_tag_labels
                FROM (
                    SELECT DISTINCT q.project_id, q.task_id, q.current_revision
                    FROM page_q q
                ) pt
                CROSS JOIN page_scope s
                JOIN annotation.annotation_revisions rev
                  ON rev.task_id = pt.task_id
                 AND rev.revision = pt.current_revision
                CROSS JOIN LATERAL jsonb_array_elements(COALESCE(rev.tags, '[]'::jsonb)) tag
                LEFT JOIN annotation.tag_schema_versions schema
                  ON (schema.organization_id, schema.project_id, schema.schema_id, schema.version)
                   = (s.organization_id, pt.project_id, rev.tag_schema_id, rev.tag_schema_version)
                CROSS JOIN LATERAL (
                    SELECT COALESCE(tag->>'label', (
                        SELECT node->>'display_name'
                        FROM jsonb_array_elements(schema.document->'nodes') node
                        WHERE node->>'tag_id' = tag->>'tag_id'
                        LIMIT 1
                    )) AS label
                ) resolved
                GROUP BY rev.task_id, rev.revision
            ), page_refs AS MATERIALIZED (
                SELECT DISTINCT data_ref, data_ref->>'data_version_id' AS data_version_id
                FROM page_q
                WHERE data_ref IS NOT NULL
            ), page_admitted AS (
                SELECT p.data_ref,
                       coalesce(
                           src.upload_id, r.upload_session_id::text, r.recording_upload_id::text
                       ) AS upload_id
                FROM page_refs pr
                CROSS JOIN page_scope s
                JOIN ingest.recording_episode_processing p
                  ON (p.organization_id, p.project_id, p.region_code)
                   = (s.organization_id, s.project_id, s.region_code)
                 AND (p.data_ref ->> 'data_version_id') = pr.data_version_id
                 AND p.data_ref = pr.data_ref
                 AND p.status = 'READY'
                 AND p.data_ref IS NOT NULL
                JOIN ingest.continuous_recordings r
                  ON (r.organization_id, r.project_id, r.region_code, r.recording_id)
                   = (p.organization_id, p.project_id, p.region_code, p.recording_id)
                LEFT JOIN ingest.mcap_processing_files m
                  ON (m.organization_id, m.project_id, m.region_code, m.recording_id)
                   = (p.organization_id, p.project_id, p.region_code, p.recording_id)
                LEFT JOIN ingest.raw_sources src
                  ON (src.organization_id, src.project_id, src.region_code, src.raw_source_id)
                   = (m.organization_id, m.project_id, m.region_code, m.raw_source_id)
                UNION ALL
                SELECT pr.data_ref,
                       src.upload_id
                FROM ingest.raw_source_episodes e
                JOIN page_scope s
                  ON (e.organization_id, e.project_id, e.region_code)
                   = (s.organization_id, s.project_id, s.region_code)
                JOIN ingest.raw_sources src
                  ON (src.organization_id, src.project_id, src.region_code, src.raw_source_id)
                   = (e.organization_id, e.project_id, e.region_code, e.raw_source_id)
                LEFT JOIN ingest.raw_ingest_jobs j
                  ON (j.organization_id, j.project_id, j.region_code, j.raw_source_id)
                   = (e.organization_id, e.project_id, e.region_code, e.raw_source_id)
                LEFT JOIN workflow.jobs w
                  ON e.data_ref IS NULL
                 AND w.organization_id = j.organization_id
                 AND w.project_id = j.project_id
                 AND w.workflow_id = j.workflow_id
                 AND w.status = 'SUCCEEDED'
                 AND w.resource_id = e.episode_id
                JOIN episode_store.versions v
                  ON (v.organization_id, v.project_id, v.region_code, v.data_version_id)
                   = (
                         e.organization_id,
                         e.project_id,
                         e.region_code,
                         coalesce(e.data_ref, w.result#>'{{derived,data}}')->>'data_version_id'
                     )
                JOIN page_refs pr
                  ON pr.data_version_id = v.data_version_id
                 AND pr.data_ref = coalesce(e.data_ref, w.result#>'{{derived,data}}')
                WHERE EXISTS (SELECT 1 FROM page_refs)
                  AND src.raw_status = 'COMMITTED'
                  AND (
                      e.status = 'READY'
                      OR (
                          e.status <> 'DISCARDED'
                          AND e.data_ref IS NULL
                          AND w.result#>'{{derived,data}}' = v.receipt_document->'data'
                      )
                  )
            ), page_batch_rows AS (
                SELECT DISTINCT a.data_ref, b.batch_number, b.created_at
                FROM page_admitted a
                CROSS JOIN page_scope s
                JOIN ingest.upload_batch_members m
                  ON (m.organization_id, m.project_id, m.region_code, m.upload_id)
                   = (s.organization_id, s.project_id, s.region_code, a.upload_id)
                JOIN ingest.upload_batches b
                  ON (b.organization_id, b.project_id, b.region_code, b.batch_key)
                   = (m.organization_id, m.project_id, m.region_code, m.batch_key)
            ), page_uploads AS MATERIALIZED (
                SELECT data_ref,
                       max(created_at) AS uploaded_at,
                       jsonb_agg(
                           jsonb_build_object(
                               'batch_number', batch_number,
                               'uploaded_at', created_at
                           )
                           ORDER BY created_at DESC, batch_number DESC
                       ) AS upload_batches
                FROM page_batch_rows
                GROUP BY data_ref
            )
            SELECT q.*,
                   coalesce(tl.current_tag_labels, ARRAY[]::text[]) AS current_tag_labels,
                   u.uploaded_at,
                   coalesce(u.upload_batches, '[]'::jsonb) AS upload_batches
            FROM page_q q
            LEFT JOIN page_tag_labels tl
              ON tl.task_id = q.task_id AND tl.revision = q.current_revision
            LEFT JOIN page_uploads u
              ON u.data_ref = q.data_ref
            ORDER BY q.updated_at DESC, q.task_id DESC
        """
        return self._read_task_rows(query, tuple(params))

    def _read_task_rows(self, query: str, params: Sequence[object]) -> tuple[AnnotationTask, ...]:
        with self._db() as (_, cursor):
            cursor.execute(query, params)
            task_rows = _rows(cursor, cursor.fetchall())
        return tuple(self._task_from_row(row) for row in task_rows)

    def list_revision_threads(
        self,
        *,
        project_id: str,
        region_code: str,
        status: AnnotationStatus | None,
        origin: RevisionOrigin | None,
        snapshot_at: datetime,
        after_updated_at: datetime | None,
        after_task_id: str | None,
        limit: int,
    ) -> tuple[AnnotationRevisionThread, ...]:
        """Read one bounded page without loading every revision aggregate.

        Both the explicit predicates and the current-setting predicates matter: the
        first makes accidental cross-scope calls empty, while the latter still protects
        an owner connection that can otherwise bypass RLS.
        """

        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT
                    task.task_id,
                    task.project_id,
                    task.region_code,
                    task.dataset_id,
                    task.dataset_version,
                    task.rollout_id,
                    task.status,
                    task.submitted_revision,
                    task.current_submission_id,
                    submission.episode_version AS current_episode_version,
                    task.approved_revision,
                    task.approved_review_id,
                    task.updated_at,
                    revision.revision AS latest_revision,
                    revision.origin AS latest_origin,
                    revision.author_id AS latest_author_id,
                    revision.content_hash AS latest_content_hash,
                    revision.created_at AS latest_created_at
                FROM annotation.annotation_tasks AS task
                INNER JOIN annotation.annotation_revisions AS revision
                  ON revision.task_id = task.task_id
                 AND revision.revision = task.current_revision
                LEFT JOIN annotation.annotation_submissions AS submission
                  ON submission.task_id = task.task_id
                 AND submission.submission_id = task.current_submission_id
                WHERE task.project_id = %s
                  AND task.region_code = %s
                  AND task.project_id = NULLIF(current_setting('app.project_id', true), '')
                  AND task.organization_id = NULLIF(
                      current_setting('app.organization_id', true), ''
                  )
                  AND task.region_code = NULLIF(current_setting('app.region_code', true), '')
                  AND task.updated_at <= %s
                  AND (%s::text IS NULL OR task.status = %s)
                  AND (%s::text IS NULL OR revision.origin = %s)
                  AND (
                      %s::timestamptz IS NULL
                      OR (task.updated_at, task.task_id) < (%s::timestamptz, %s::text)
                  )
                ORDER BY task.updated_at DESC, task.task_id DESC
                LIMIT %s
                """,
                (
                    project_id,
                    region_code,
                    snapshot_at,
                    None if status is None else status.value,
                    None if status is None else status.value,
                    None if origin is None else origin.value,
                    None if origin is None else origin.value,
                    after_updated_at,
                    after_updated_at,
                    after_task_id,
                    limit,
                ),
            )
            return tuple(
                self._revision_thread_from_row(row) for row in _rows(cursor, cursor.fetchall())
            )

    def append_revision_thread_list_audit(
        self,
        *,
        project_id: str,
        region_code: str,
        actor_id: str,
        request_id: str,
        status: AnnotationStatus | None,
        origin: RevisionOrigin | None,
        limit: int,
    ) -> None:
        with self._db() as (connection, cursor):
            require_repository_scope(cursor, project_id=project_id, region_code=region_code)
            cursor.execute(
                """
                INSERT INTO core.audit_events (
                    audit_id, project_id, region_code, actor_id, action,
                    resource_type, resource_id, request_id, before_hash,
                    after_hash, details, occurred_at
                ) VALUES (
                    %s, %s, %s, %s, 'annotation.revision_thread.listed',
                    'annotation_revision_thread', %s, %s, NULL,
                    NULL, %s::jsonb, now()
                )
                """,
                (
                    str(uuid4()),
                    project_id,
                    region_code,
                    actor_id,
                    f"{project_id}:{region_code}",
                    request_id,
                    json.dumps(
                        {
                            "status": None if status is None else status.value,
                            "origin": None if origin is None else origin.value,
                            "limit": limit,
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                ),
            )
            connection.commit()

    def compare_and_swap(
        self,
        aggregate: AnnotationAggregate,
        *,
        expected_state_version: int,
    ) -> bool:
        validate_aggregate(aggregate)
        task = aggregate.task
        with self._db() as (connection, cursor):
            require_repository_scope(
                cursor,
                project_id=task.project_id,
                region_code=task.region_code,
            )
            cursor.execute(
                """
                SELECT organization_id, current_revision, state_version, status,
                       assignee_id, current_submission_id
                FROM annotation.annotation_tasks
                WHERE task_id = %s
                  AND project_id = NULLIF(current_setting('app.project_id', true), '')
                  AND organization_id = NULLIF(
                      current_setting('app.organization_id', true), ''
                  )
                  AND region_code = NULLIF(current_setting('app.region_code', true), '')
                FOR UPDATE
                """,
                (task.task_id,),
            )
            locked_raw = cursor.fetchone()
            if locked_raw is None:
                connection.rollback()
                return False
            locked = _row(cursor, locked_raw)
            if _as_int(locked["state_version"]) != expected_state_version:
                connection.rollback()
                return False
            previous_revision = _as_int(locked["current_revision"])
            latest_submission = next(
                (
                    item
                    for item in reversed(aggregate.submissions)
                    if item.submission_id == task.current_submission_id
                ),
                None,
            )
            is_delete_submission = (
                latest_submission is not None
                and latest_submission.submission_kind is SubmissionKind.DELETE_DATA
            )
            checks_tags = (
                not is_delete_submission
                and (
                    task.current_revision > previous_revision
                    or task.status in {AnnotationStatus.SUBMITTED, AnnotationStatus.APPROVED}
                )
            )
            if (
                checks_tags
                and aggregate.revisions[-1].tags
                and scheme_tag_names(cursor, task, lock_plan=True) != task.allowed_tags
            ):
                connection.rollback()
                return False
            if task.state_version != expected_state_version + 1:
                raise ValueError("replacement must increment state_version exactly once")
            if task.current_revision not in {previous_revision, previous_revision + 1}:
                raise ValueError("a transaction may append at most one revision")

            cursor.execute(
                """
                UPDATE annotation.annotation_tasks
                SET assignee_id = %s,
                    current_revision = %s,
                    state_version = %s,
                    status = %s,
                    submitted_revision = %s,
                    submitted_by = %s,
                    current_submission_id = %s,
                    approved_revision = %s,
                    approved_review_id = %s,
                    etag = %s,
                    updated_at = %s
                WHERE task_id = %s AND state_version = %s
                  AND project_id = NULLIF(current_setting('app.project_id', true), '')
                  AND organization_id = NULLIF(
                      current_setting('app.organization_id', true), ''
                  )
                  AND region_code = NULLIF(current_setting('app.region_code', true), '')
                RETURNING task_id
                """,
                (
                    task.assignee_id,
                    task.current_revision,
                    task.state_version,
                    task.status.value,
                    task.submitted_revision,
                    task.submitted_by,
                    task.current_submission_id,
                    task.approved_revision,
                    task.approved_review_id,
                    task.etag,
                    task.updated_at,
                    task.task_id,
                    expected_state_version,
                ),
            )
            if cursor.fetchone() is None:
                connection.rollback()
                return False
            if task.current_revision == previous_revision + 1:
                self._insert_revision(cursor, aggregate.revisions[-1])
            cursor.execute(
                """
                SELECT
                    (SELECT count(*) FROM annotation.annotation_reviews
                      WHERE task_id = %s) AS review_count,
                    (SELECT count(*) FROM annotation.annotation_mutations
                      WHERE task_id = %s) AS mutation_count,
                    (SELECT count(*) FROM annotation.annotation_submissions
                      WHERE task_id = %s) AS submission_count,
                    (SELECT count(*) FROM annotation.annotation_submission_mutations
                      WHERE task_id = %s) AS submission_mutation_count
                """,
                (task.task_id, task.task_id, task.task_id, task.task_id),
            )
            counts_row = _row(cursor, cursor.fetchone())
            review_count = _as_int(counts_row["review_count"])
            mutation_count = _as_int(counts_row["mutation_count"])
            submission_count = _as_int(counts_row["submission_count"])
            submission_mutation_count = _as_int(counts_row["submission_mutation_count"])
            new_reviews = aggregate.reviews[review_count:]
            if new_reviews:
                self._insert_missing_reviews(cursor, new_reviews)
            if len(aggregate.mutations) > mutation_count:
                self._insert_missing_mutations(cursor, aggregate.mutations[mutation_count:])
            if len(aggregate.submissions) > submission_count:
                self._insert_missing_submissions(cursor, aggregate.submissions[submission_count:])
            if len(aggregate.submission_mutations) > submission_mutation_count:
                self._insert_missing_submission_mutations(
                    cursor, aggregate.submission_mutations[submission_mutation_count:]
                )
            submissions_by_id = {item.submission_id: item for item in aggregate.submissions}
            approved_delete_review = next(
                (
                    review
                    for review in new_reviews
                    if review.decision is ReviewDecision.APPROVE
                    and (sub := submissions_by_id.get(review.submission_id)) is not None
                    and sub.submission_kind is SubmissionKind.DELETE_DATA
                ),
                None,
            )
            if approved_delete_review is not None:
                self._retire_deleted_episode(cursor, task=task, review=approved_delete_review)
            self._insert_transition_audit(cursor, aggregate=aggregate, previous=locked)
            connection.commit()
            return True

    @staticmethod
    def _retire_deleted_episode(
        cursor: DbApiCursor,
        *,
        task: AnnotationTask,
        review: AnnotationReview,
    ) -> None:
        if task.data_ref is None:
            raise AnnotationConflictError("无法归档删除：标注任务未绑定固定 Episode 数据。")
        identity = task.data_ref.identity
        scope = (identity.organization_id, identity.project_id, identity.region_code)
        data_version_id = task.data_ref.data_version_id
        cursor.execute(
            """
            SELECT 1 FROM episode_store.versions
            WHERE (organization_id, project_id, region_code, dataset_id, episode_id, data_version_id)
                = (%s, %s, %s, %s, %s, %s)
            FOR UPDATE
            """,
            (*scope, identity.dataset_id, identity.episode_id, data_version_id),
        )
        if cursor.fetchone() is None:
            raise AnnotationConflictError("无法归档删除：未找到对应的已入库 Episode 版本。")
        cursor.execute(
            """
            UPDATE ingest.recording_episode_processing
            SET status = 'DISCARDED', updated_at = now()
            WHERE (organization_id, project_id, region_code, dataset_id) = (%s, %s, %s, %s)
              AND data_ref->>'data_version_id' = %s
              AND status = 'READY'
            RETURNING recording_id, annotation_task_id
            """,
            (*scope, identity.dataset_id, data_version_id),
        )
        processed = cursor.fetchone()
        if processed is None:
            processed_recording_id = identity.rollout_id
        elif isinstance(processed, dict):
            processed_recording_id = str(processed["recording_id"])
        else:
            processed_recording_id = str(processed[0])
        cursor.execute(
            """
            UPDATE ingest.raw_source_episodes
            SET status = 'DISCARDED', updated_at = now()
            WHERE (organization_id, project_id, region_code) = (%s, %s, %s)
              AND data_ref->>'data_version_id' = %s
              AND status = 'READY'
            """,
            (*scope, data_version_id),
        )
        cursor.execute(
            """
            INSERT INTO episode_store.qc_retired_versions (
                organization_id, project_id, region_code, dataset_id, episode_id,
                data_version_id, recording_id, annotation_task_id, report_id
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            (
                *scope,
                identity.dataset_id,
                identity.episode_id,
                data_version_id,
                processed_recording_id,
                task.task_id,
                f"annotation-review:{review.review_id}",
            ),
        )
