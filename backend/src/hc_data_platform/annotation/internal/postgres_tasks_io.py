"""Hydration and batch insert helpers for _PostgresAnnotationTasksMixin."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import datetime
from typing import cast
from uuid import uuid4

from hc_data_platform.continuous_recordings.presentation import (
    decoded_source_name,
    duration_seconds_from_ns,
    readable_source_display_name,
)
from hc_data_platform.dataset_registry.display_labels import annotation_task_label

from ..models import (
    AnnotationMutationRecord,
    AnnotationOperation,
    AnnotationReview,
    AnnotationReviewCheck,
    AnnotationRevision,
    AnnotationRevisionThread,
    AnnotationRevisionThreadRevision,
    AnnotationStatus,
    AnnotationSubmission,
    AnnotationSubmissionMutationRecord,
    AnnotationTag,
    AnnotationTask,
    AnnotationTaskCreationSource,
    AnnotationTaskKind,
    EpisodeOutcome,
    OperationKind,
    ReviewCheckKind,
    ReviewDecision,
    RevisionOrigin,
    SubmissionKind,
)
from ..ports import AnnotationAggregate
from ..repository import validate_aggregate
from ..task_labels import scheme_tag_names
from .postgres_contracts import (
    DbApiConnection,
    DbApiCursor,
    _as_int,
    _as_json,
    _data_ref,
    _row,
    _rows,
    data_ref_json,
    require_repository_scope,
)


class _PostgresAnnotationTasksIOMixin:
    def _db(self) -> AbstractContextManager[tuple[DbApiConnection, DbApiCursor]]:
        raise NotImplementedError

    def _load_one(self, query: str, params: Sequence[object]) -> AnnotationAggregate | None:
        with self._db() as (_, cursor):
            cursor.execute(query, params)
            raw = cursor.fetchone()
            if raw is None:
                return None
            task = self._task_from_row(_row(cursor, raw))
            return self._load_related_with_cursor(cursor, task)

    def _load_related(self, task: AnnotationTask) -> AnnotationAggregate:
        with self._db() as (_, cursor):
            return self._load_related_with_cursor(cursor, task)

    def _load_related_with_cursor(
        self, cursor: DbApiCursor, task: AnnotationTask
    ) -> AnnotationAggregate:
        require_repository_scope(
            cursor,
            project_id=task.project_id,
            region_code=task.region_code,
        )
        task = task.model_copy(update={"allowed_tags": scheme_tag_names(cursor, task)})
        cursor.execute(
            """
            SELECT task_id, revision, parent_revision, author_id,
                   client_mutation_id, base_lance_version, tag_schema_id,
                   tag_schema_version, tags, origin, episode_outcome,
                   content_hash, created_at, data_ref
            FROM annotation.annotation_revisions
            WHERE task_id = %s
            ORDER BY revision
            """,
            (task.task_id,),
        )
        revision_rows = _rows(cursor, cursor.fetchall())
        cursor.execute(
            """
            SELECT task_id, revision, operation_id, kind, start_step, end_step,
                   reason, modality_scope
            FROM annotation.annotation_operations
            WHERE task_id = %s
            ORDER BY revision, operation_sequence
            """,
            (task.task_id,),
        )
        operation_rows = _rows(cursor, cursor.fetchall())
        cursor.execute(
            """
            SELECT review_id, submission_id, task_id, revision, reviewer_id,
                   decision, checked_kinds, comment, created_at, data_ref
            FROM annotation.annotation_reviews
            WHERE task_id = %s
            ORDER BY created_at, review_id
            """,
            (task.task_id,),
        )
        review_rows = _rows(cursor, cursor.fetchall())
        cursor.execute(
            """
            SELECT task_id, client_mutation_id, actor_id, request_fingerprint,
                   expected_revision, request_etag, result_revision, result_etag, created_at
            FROM annotation.annotation_mutations
            WHERE task_id = %s
            ORDER BY created_at, client_mutation_id
            """,
            (task.task_id,),
        )
        mutation_rows = _rows(cursor, cursor.fetchall())
        cursor.execute(
            """
            SELECT submission_id, task_id, episode_version, revision, submitted_by,
                   base_lance_version, tag_schema_id, tag_schema_version,
                   tag_schema_hash, revision_content_hash, submission_kind,
                   submission_reason, checks, created_at, data_ref
            FROM annotation.annotation_submissions
            WHERE task_id = %s
            ORDER BY created_at, submission_id
            """,
            (task.task_id,),
        )
        submission_rows = _rows(cursor, cursor.fetchall())
        cursor.execute(
            """
            SELECT task_id, idempotency_key, actor_id, request_fingerprint,
                   submission_id, result_etag, created_at
            FROM annotation.annotation_submission_mutations
            WHERE task_id = %s
            ORDER BY created_at, idempotency_key
            """,
            (task.task_id,),
        )
        submission_mutation_rows = _rows(cursor, cursor.fetchall())

        operations: dict[int, list[AnnotationOperation]] = {}
        for row in operation_rows:
            number = _as_int(row["revision"])
            operations.setdefault(number, []).append(
                AnnotationOperation(
                    operation_id=str(row["operation_id"]),
                    kind=OperationKind(str(row["kind"])),
                    start_step=_as_int(row["start_step"]),
                    end_step=_as_int(row["end_step"]),
                    reason=str(row["reason"]),
                    modality_scope="ALL_MODALITIES",
                )
            )
        revisions = tuple(
            AnnotationRevision(
                task_id=str(row["task_id"]),
                revision=_as_int(row["revision"]),
                parent_revision=(
                    None if row["parent_revision"] is None else _as_int(row["parent_revision"])
                ),
                author_id=str(row["author_id"]),
                client_mutation_id=str(row["client_mutation_id"]),
                base_lance_version=(
                    None
                    if row["base_lance_version"] is None
                    else _as_int(row["base_lance_version"])
                ),
                data_ref=_data_ref(row),
                tag_schema_id=str(row["tag_schema_id"]),
                tag_schema_version=_as_int(row["tag_schema_version"]),
                tags=tuple(AnnotationTag.model_validate(item) for item in _as_json(row["tags"])),
                operations=tuple(operations.get(_as_int(row["revision"]), ())),
                origin=RevisionOrigin(str(row["origin"])),
                episode_outcome=EpisodeOutcome(str(row["episode_outcome"])),
                content_hash=str(row["content_hash"]),
                created_at=cast(datetime, row["created_at"]),
            )
            for row in revision_rows
        )
        reviews = tuple(
            AnnotationReview(
                review_id=str(row["review_id"]),
                data_ref=_data_ref(row),
                submission_id=row["submission_id"],
                task_id=str(row["task_id"]),
                revision=_as_int(row["revision"]),
                reviewer_id=str(row["reviewer_id"]),
                decision=ReviewDecision(str(row["decision"])),
                checked_kinds=tuple(
                    ReviewCheckKind(item) for item in _as_json(row["checked_kinds"])
                ),
                comment=str(row["comment"]),
                created_at=cast(datetime, row["created_at"]),
            )
            for row in review_rows
        )
        mutations = tuple(
            AnnotationMutationRecord(
                task_id=str(row["task_id"]),
                client_mutation_id=str(row["client_mutation_id"]),
                actor_id=str(row["actor_id"]),
                request_fingerprint=str(row["request_fingerprint"]),
                expected_revision=_as_int(row["expected_revision"]),
                request_etag=str(row["request_etag"]),
                result_revision=_as_int(row["result_revision"]),
                result_etag=str(row["result_etag"]),
                created_at=cast(datetime, row["created_at"]),
            )
            for row in mutation_rows
        )
        submissions = tuple(
            AnnotationSubmission(
                submission_id=str(row["submission_id"]),
                task_id=str(row["task_id"]),
                episode_version=_as_int(row["episode_version"]),
                revision=_as_int(row["revision"]),
                submitted_by=str(row["submitted_by"]),
                base_lance_version=(
                    None
                    if row["base_lance_version"] is None
                    else _as_int(row["base_lance_version"])
                ),
                data_ref=_data_ref(row),
                tag_schema_id=str(row["tag_schema_id"]),
                tag_schema_version=_as_int(row["tag_schema_version"]),
                tag_schema_hash=str(row["tag_schema_hash"]),
                revision_content_hash=str(row["revision_content_hash"]),
                submission_kind=SubmissionKind(str(row.get("submission_kind") or "ANNOTATION")),
                submission_reason=str(row.get("submission_reason") or ""),
                checks=tuple(
                    AnnotationReviewCheck.model_validate(item) for item in _as_json(row["checks"])
                ),
                created_at=cast(datetime, row["created_at"]),
            )
            for row in submission_rows
        )
        submission_mutations = tuple(
            AnnotationSubmissionMutationRecord(
                task_id=str(row["task_id"]),
                idempotency_key=str(row["idempotency_key"]),
                actor_id=str(row["actor_id"]),
                request_fingerprint=str(row["request_fingerprint"]),
                submission_id=str(row["submission_id"]),
                result_etag=str(row["result_etag"]),
                created_at=cast(datetime, row["created_at"]),
            )
            for row in submission_mutation_rows
        )
        aggregate = AnnotationAggregate(
            task=task,
            revisions=revisions,
            reviews=reviews,
            mutations=mutations,
            submissions=submissions,
            submission_mutations=submission_mutations,
        )
        validate_aggregate(aggregate)
        return aggregate

    @staticmethod
    def _task_from_row(row: Mapping[str, object]) -> AnnotationTask:
        raw_source = cast(str | None, row.get("queue_source_path"))
        source_file_name = decoded_source_name(raw_source)
        started_at = cast(datetime | None, row.get("queue_capture_started_at"))
        ended_at = cast(datetime | None, row.get("queue_capture_ended_at"))
        source_display_name = readable_source_display_name(
            raw_source,
            storage_prefix=cast(str | None, row.get("queue_storage_prefix")),
            capture_started_at=started_at,
        )
        duration_sec = duration_seconds_from_ns(
            cast(int | str | None, row.get("queue_duration_ns")),
            started_at=started_at,
            ended_at=ended_at,
        )
        label_source = source_display_name or source_file_name
        return AnnotationTask(
            current_tag_labels=tuple(cast(Sequence[str], row.get("current_tag_labels") or ())),
            collection_task_id=cast(str | None, row.get("collection_task_id")),
            collection_task_code=cast(str | None, row.get("queue_task_code")),
            collection_task_name=cast(str | None, row.get("queue_task_name")),
            source_file_name=source_file_name,
            source_display_name=source_display_name,
            duration_sec=duration_sec,
            uploaded_at=cast(datetime | None, row.get("uploaded_at")),
            upload_batches=_as_json(row.get("upload_batches")),
            display_label=(
                annotation_task_label(
                    None if row.get("queue_ordinal") is None else _as_int(row["queue_ordinal"]),
                    cast(str | None, row.get("queue_task_code")),
                    label_source,
                )
                if row.get("queue_ordinal") is not None or label_source is not None
                else None
            ),
            task_id=str(row["task_id"]),
            project_id=str(row["project_id"]),
            region_code=(None if row["region_code"] is None else str(row["region_code"])),
            dataset_id=str(row["dataset_id"]),
            dataset_version=_as_int(row["dataset_version"]),
            base_lance_version=(
                None if row["base_lance_version"] is None else _as_int(row["base_lance_version"])
            ),
            data_ref=_data_ref(row),
            base_step_count=(
                None if row["base_step_count"] is None else _as_int(row["base_step_count"])
            ),
            tag_schema_id=str(row["tag_schema_id"]),
            tag_schema_version=_as_int(row["tag_schema_version"]),
            rollout_id=str(row["rollout_id"]),
            task_kind=AnnotationTaskKind(str(row["task_kind"])),
            creation_source=AnnotationTaskCreationSource(str(row["creation_source"])),
            source_workflow_id=(
                None if row["source_workflow_id"] is None else str(row["source_workflow_id"])
            ),
            assignee_id=None if row["assignee_id"] is None else str(row["assignee_id"]),
            current_revision=_as_int(row["current_revision"]),
            state_version=_as_int(row["state_version"]),
            status=AnnotationStatus(str(row["status"])),
            submitted_revision=(
                None if row["submitted_revision"] is None else _as_int(row["submitted_revision"])
            ),
            submitted_by=(None if row["submitted_by"] is None else str(row["submitted_by"])),
            current_submission_id=(
                None if row["current_submission_id"] is None else str(row["current_submission_id"])
            ),
            current_submission_kind=(
                None
                if row.get("current_submission_kind") is None
                else SubmissionKind(str(row["current_submission_kind"]))
            ),
            approved_revision=(
                None if row["approved_revision"] is None else _as_int(row["approved_revision"])
            ),
            approved_review_id=(
                None if row["approved_review_id"] is None else str(row["approved_review_id"])
            ),
            etag=str(row["etag"]),
            created_at=cast(datetime, row["created_at"]),
            updated_at=cast(datetime, row["updated_at"]),
        )

    @staticmethod
    def _revision_thread_from_row(row: Mapping[str, object]) -> AnnotationRevisionThread:
        return AnnotationRevisionThread(
            task_id=str(row["task_id"]),
            project_id=str(row["project_id"]),
            region_code=str(row["region_code"]),
            dataset_id=str(row["dataset_id"]),
            dataset_version=_as_int(row["dataset_version"]),
            rollout_id=str(row["rollout_id"]),
            status=AnnotationStatus(str(row["status"])),
            latest_revision=AnnotationRevisionThreadRevision(
                revision=_as_int(row["latest_revision"]),
                origin=RevisionOrigin(str(row["latest_origin"])),
                author_id=str(row["latest_author_id"]),
                content_hash=str(row["latest_content_hash"]),
                created_at=cast(datetime, row["latest_created_at"]),
            ),
            submitted_revision=(
                None if row["submitted_revision"] is None else _as_int(row["submitted_revision"])
            ),
            current_submission_id=(
                None if row["current_submission_id"] is None else str(row["current_submission_id"])
            ),
            current_episode_version=(
                None
                if row["current_episode_version"] is None
                else _as_int(row["current_episode_version"])
            ),
            approved_revision=(
                None if row["approved_revision"] is None else _as_int(row["approved_revision"])
            ),
            approved_review_id=(
                None if row["approved_review_id"] is None else str(row["approved_review_id"])
            ),
            updated_at=cast(datetime, row["updated_at"]),
        )

    @staticmethod
    def _insert_revision(cursor: DbApiCursor, revision: AnnotationRevision) -> None:
        cursor.execute(
            """
            INSERT INTO annotation.annotation_revisions (
                task_id, revision, parent_revision, author_id,
                client_mutation_id, base_lance_version, tag_schema_id,
                tag_schema_version, tags, origin, content_hash, created_at, data_ref,
                episode_outcome
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb,
                %s, %s, %s, %s::jsonb, %s
            )
            """,
            (
                revision.task_id,
                revision.revision,
                revision.parent_revision,
                revision.author_id,
                revision.client_mutation_id,
                revision.base_lance_version,
                revision.tag_schema_id,
                revision.tag_schema_version,
                json.dumps([tag.model_dump(mode="json") for tag in revision.tags]),
                revision.origin.value,
                revision.content_hash,
                revision.created_at,
                data_ref_json(revision.data_ref),
                revision.episode_outcome.value,
            ),
        )
        for sequence, operation in enumerate(revision.operations):
            cursor.execute(
                """
                INSERT INTO annotation.annotation_operations (
                    task_id, revision, operation_id, operation_sequence, kind,
                    start_step, end_step, reason, modality_scope
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'ALL_MODALITIES')
                """,
                (
                    revision.task_id,
                    revision.revision,
                    operation.operation_id,
                    sequence,
                    operation.kind.value,
                    operation.start_step,
                    operation.end_step,
                    operation.reason,
                ),
            )

    @staticmethod
    def _insert_transition_audit(
        cursor: DbApiCursor,
        *,
        aggregate: AnnotationAggregate,
        previous: Mapping[str, object],
    ) -> None:
        task = aggregate.task
        previous_revision = _as_int(previous["current_revision"])
        previous_status = str(previous["status"])
        previous_assignee = (
            None if previous["assignee_id"] is None else str(previous["assignee_id"])
        )
        previous_submission = (
            None
            if previous["current_submission_id"] is None
            else str(previous["current_submission_id"])
        )

        action: str
        actor_id: str
        resource_type: str
        resource_id: str
        occurred_at: datetime
        details: dict[str, object]
        if task.current_revision == previous_revision + 1:
            revision = aggregate.revisions[-1]
            mutation = aggregate.mutations[-1]
            action = {
                RevisionOrigin.ANNOTATION: "annotation.revision.created",
                RevisionOrigin.ANNOTATION_RESTORE: "annotation.revision.restored",
            }[revision.origin]
            actor_id = mutation.actor_id
            resource_type = "annotation_revision"
            resource_id = f"{task.task_id}:{revision.revision}"
            occurred_at = revision.created_at
            details = {
                "origin": revision.origin.value,
                "revision": revision.revision,
                "operation_count": len(revision.operations),
                "tag_count": len(revision.tags),
            }
        elif task.current_submission_id != previous_submission:
            submission = next(
                item
                for item in reversed(aggregate.submissions)
                if item.submission_id == task.current_submission_id
            )
            action = "annotation.submission.created"
            actor_id = submission.submitted_by
            resource_type = "annotation_submission"
            resource_id = submission.submission_id
            occurred_at = submission.created_at
            details = {
                "revision": submission.revision,
                "submission_kind": submission.submission_kind.value,
            }
        elif aggregate.reviews and task.status.value != previous_status:
            review = aggregate.reviews[-1]
            action = {
                ReviewDecision.APPROVE: "annotation.review.approved",
                ReviewDecision.NEEDS_REVISION: "annotation.review.needs_revision",
                ReviewDecision.REJECT: "annotation.review.rejected",
            }[review.decision]
            actor_id = review.reviewer_id
            resource_type = "annotation_review"
            resource_id = review.review_id
            occurred_at = review.created_at
            target_submission = next(
                (
                    item
                    for item in aggregate.submissions
                    if item.submission_id == review.submission_id
                ),
                None,
            )
            details = {
                "decision": review.decision.value,
                "revision": review.revision,
                "submission_id": review.submission_id,
                **(
                    {"submission_kind": target_submission.submission_kind.value}
                    if target_submission is not None
                    else {}
                ),
                **(
                    {"retired": True}
                    if target_submission is not None
                    and target_submission.submission_kind is SubmissionKind.DELETE_DATA
                    and review.decision is ReviewDecision.APPROVE
                    else {}
                ),
            }
        elif task.assignee_id != previous_assignee and task.assignee_id is not None:
            action = "annotation.task.claimed"
            actor_id = task.assignee_id
            resource_type = "annotation_task"
            resource_id = task.task_id
            occurred_at = task.updated_at
            details = {}
        else:
            raise ValueError("annotation transition has no auditable kind")

        cursor.execute(
            """
            INSERT INTO core.audit_events (
                audit_id, organization_id, project_id, region_code, actor_id,
                action, resource_type, resource_id, request_id, details, occurred_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s,
                NULLIF(current_setting('app.request_id', true), ''), %s::jsonb, %s
            )
            """,
            (
                str(uuid4()),
                str(previous["organization_id"]),
                task.project_id,
                task.region_code,
                actor_id,
                action,
                resource_type,
                resource_id,
                json.dumps(details, sort_keys=True, separators=(",", ":")),
                occurred_at,
            ),
        )

    @staticmethod
    def _insert_missing_reviews(cursor: DbApiCursor, reviews: Sequence[AnnotationReview]) -> None:
        for review in reviews:
            cursor.execute(
                """
                INSERT INTO annotation.annotation_reviews (
                    review_id, submission_id, task_id, revision, reviewer_id,
                    decision, checked_kinds, comment, created_at, data_ref
                ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s::jsonb)
                ON CONFLICT (review_id) DO NOTHING
                """,
                (
                    review.review_id,
                    review.submission_id,
                    review.task_id,
                    review.revision,
                    review.reviewer_id,
                    review.decision.value,
                    json.dumps([kind.value for kind in review.checked_kinds]),
                    review.comment,
                    review.created_at,
                    data_ref_json(review.data_ref),
                ),
            )

    @staticmethod
    def _insert_missing_submissions(
        cursor: DbApiCursor, submissions: Sequence[AnnotationSubmission]
    ) -> None:
        for submission in submissions:
            cursor.execute(
                """
                INSERT INTO annotation.annotation_submissions (
                    submission_id, task_id, episode_version, revision, submitted_by,
                    base_lance_version, tag_schema_id, tag_schema_version,
                    tag_schema_hash, revision_content_hash, submission_kind,
                    submission_reason, checks, created_at, data_ref
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s::jsonb
                )
                ON CONFLICT (submission_id) DO NOTHING
                """,
                (
                    submission.submission_id,
                    submission.task_id,
                    submission.episode_version,
                    submission.revision,
                    submission.submitted_by,
                    submission.base_lance_version,
                    submission.tag_schema_id,
                    submission.tag_schema_version,
                    submission.tag_schema_hash,
                    submission.revision_content_hash,
                    submission.submission_kind.value,
                    submission.submission_reason,
                    json.dumps([check.model_dump(mode="json") for check in submission.checks]),
                    submission.created_at,
                    data_ref_json(submission.data_ref),
                ),
            )

    @staticmethod
    def _insert_missing_submission_mutations(
        cursor: DbApiCursor,
        mutations: Sequence[AnnotationSubmissionMutationRecord],
    ) -> None:
        for mutation in mutations:
            cursor.execute(
                """
                INSERT INTO annotation.annotation_submission_mutations (
                    task_id, idempotency_key, actor_id, request_fingerprint,
                    submission_id, result_etag, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (task_id, idempotency_key) DO NOTHING
                """,
                (
                    mutation.task_id,
                    mutation.idempotency_key,
                    mutation.actor_id,
                    mutation.request_fingerprint,
                    mutation.submission_id,
                    mutation.result_etag,
                    mutation.created_at,
                ),
            )

    @staticmethod
    def _insert_missing_mutations(
        cursor: DbApiCursor, mutations: Sequence[AnnotationMutationRecord]
    ) -> None:
        for mutation in mutations:
            cursor.execute(
                """
                INSERT INTO annotation.annotation_mutations (
                    task_id, client_mutation_id, actor_id, request_fingerprint,
                    expected_revision, request_etag, result_revision, result_etag, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (task_id, client_mutation_id) DO NOTHING
                """,
                (
                    mutation.task_id,
                    mutation.client_mutation_id,
                    mutation.actor_id,
                    mutation.request_fingerprint,
                    mutation.expected_revision,
                    mutation.request_etag,
                    mutation.result_revision,
                    mutation.result_etag,
                    mutation.created_at,
                ),
            )
