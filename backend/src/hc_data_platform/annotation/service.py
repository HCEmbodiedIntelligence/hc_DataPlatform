"""Immutable annotation workflow and non-destructive interval semantics."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from uuid import uuid4

from hc_data_platform.core.pagination import CursorCodec
from hc_data_platform.episode_store.models import DataVersionRef

from .internal.errors import (
    AnnotationClaimConflictError as AnnotationClaimConflictError,
)
from .internal.errors import (
    AnnotationConflictError as AnnotationConflictError,
)
from .internal.errors import (
    AnnotationError as AnnotationError,
)
from .internal.errors import (
    AnnotationIdempotencyConflictError as AnnotationIdempotencyConflictError,
)
from .internal.errors import (
    AnnotationMutationConflictError as AnnotationMutationConflictError,
)
from .internal.errors import (
    AnnotationNotFoundError as AnnotationNotFoundError,
)
from .internal.errors import (
    AnnotationPermissionError as AnnotationPermissionError,
)
from .internal.errors import (
    AnnotationPolicyUnconfirmedError as AnnotationPolicyUnconfirmedError,
)
from .internal.errors import (
    AnnotationRestoreTargetError as AnnotationRestoreTargetError,
)
from .internal.errors import (
    AnnotationValidationError as AnnotationValidationError,
)
from .internal.errors import (
    DisabledAutoAnnotationProvider as DisabledAutoAnnotationProvider,
)
from .internal.errors import (
    FeatureDisabledError as FeatureDisabledError,
)
from .internal.errors import (
    InvalidAnnotationStateError as InvalidAnnotationStateError,
)
from .internal.errors import (
    TagSchemaImmutableError as TagSchemaImmutableError,
)
from .internal.errors import (
    _fingerprint_save,
    _fingerprint_submit,
    _interval_difference,
)
from .internal.errors import (
    annotation_etag as annotation_etag,
)
from .internal.errors import (
    normalize_operations as normalize_operations,
)
from .internal.query_helpers import _AnnotationQueryMixin
from .models import (
    AnnotationApprovedV1,
    AnnotationMutationRecord,
    AnnotationOperation,
    AnnotationReview,
    AnnotationReviewCheck,
    AnnotationRevision,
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
    ReviewCheckStatus,
    ReviewDecision,
    RevisionOrigin,
    SelfReviewPolicy,
    SubmissionKind,
    TagSchemaDocument,
    TagSchemaStatus,
    TagSchemaTarget,
    TagSchemaVersion,
    utc_now,
)
from .ports import ActorContext, AnnotationAggregate, AnnotationRepositoryPort
from .repository import InMemoryAnnotationRepository
from .validation import (
    revision_content_hash,
    schema_content_hash,
)


class AnnotationService(_AnnotationQueryMixin):
    """Application service coordinating tag schemas, claims, drafts, reviews, and self-review."""

    _READ_CAPABILITY = "annotation_task.read"

    def __init__(
        self,
        repository: AnnotationRepositoryPort,
        *,
        clock: Callable[[], datetime] = utc_now,
        id_factory: Callable[[], str] = lambda: str(uuid4()),
        self_review_policy: SelfReviewPolicy = SelfReviewPolicy.ALLOW,
        cursor_secret: str = "annotation-revision-cursor-secret",
    ) -> None:
        self._repository = repository
        self._clock = clock
        self._id_factory = id_factory
        self._self_review_policy = self_review_policy
        self._cursor = CursorCodec(cursor_secret)

    def create_tag_schema_version(
        self,
        *,
        project_id: str,
        name: str,
        document: TagSchemaDocument,
        compatible_targets: Sequence[TagSchemaTarget] = (),
        actor: ActorContext,
        schema_id: str | None = None,
        version: int | None = None,
    ) -> TagSchemaVersion:
        self._authorize_project(project_id, actor, capability="data_schema.publish")
        identity = self._identity(actor, project_id)
        resolved_id = schema_id or self._id_factory()
        existing = self._repository.list_tag_schema_versions(
            project_id=project_id, schema_id=resolved_id
        )
        resolved_version = version if version is not None else len(existing) + 1
        schema = TagSchemaVersion(
            schema_id=resolved_id,
            project_id=project_id,
            name=name,
            version=resolved_version,
            document=document,
            compatible_targets=tuple(compatible_targets),
            content_hash=schema_content_hash(document),
            created_by=identity.actor_id,
            created_at=self._clock(),
        )
        persisted = self._repository.create_tag_schema_version(schema)
        if persisted != schema:
            raise TagSchemaImmutableError(
                "the Tag Schema version already exists with different immutable content"
            )
        return persisted

    def publish_tag_schema_version(
        self,
        *,
        project_id: str,
        schema_id: str,
        version: int,
        actor: ActorContext,
    ) -> TagSchemaVersion:
        self._authorize_project(project_id, actor, capability="data_schema.publish")
        draft = self._repository.get_tag_schema_version(schema_id=schema_id, version=version)
        if draft is None or draft.project_id != project_id:
            raise AnnotationNotFoundError("Tag Schema version does not exist")
        if draft.status is TagSchemaStatus.PUBLISHED:
            return draft
        published = draft.model_copy(
            update={
                "status": TagSchemaStatus.PUBLISHED,
                "published_by": self._identity(actor, project_id).actor_id,
                "published_at": self._clock(),
            }
        )
        if not self._repository.publish_tag_schema_version(draft, published):
            latest = self._repository.get_tag_schema_version(schema_id=schema_id, version=version)
            if latest is not None and latest.status is TagSchemaStatus.PUBLISHED:
                return latest
            raise TagSchemaImmutableError("Tag Schema version changed concurrently")
        return published

    def create_task(
        self,
        *,
        task_id: str,
        project_id: str,
        dataset_id: str,
        dataset_version: int,
        rollout_id: str,
        region_code: str | None = None,
        task_kind: AnnotationTaskKind = AnnotationTaskKind.TAGGING,
        creation_source: AnnotationTaskCreationSource = AnnotationTaskCreationSource.SYSTEM_LANCE,
        source_workflow_id: str | None = None,
        base_lance_version: int | None = None,
        data_ref: DataVersionRef | None = None,
        base_step_count: int | None = None,
        tag_schema_id: str = "default-flat",
        tag_schema_version: int = 1,
    ) -> AnnotationTask:
        now = self._clock()
        if data_ref is not None and base_lance_version is not None:
            raise ValueError("Episode annotation cannot borrow a Lance version")
        resolved_lance_version = (
            None
            if data_ref is not None
            else dataset_version
            if base_lance_version is None
            else base_lance_version
        )
        if data_ref is not None:
            creation_source = AnnotationTaskCreationSource.SYSTEM_EPISODE
        schema = self._schema_for(project_id, tag_schema_id, tag_schema_version)
        if schema.status is not TagSchemaStatus.PUBLISHED:
            raise InvalidAnnotationStateError(
                "annotation tasks must pin a published Tag Schema version"
            )
        initial_hash = revision_content_hash(
            base_lance_version=resolved_lance_version,
            data_ref=data_ref,
            tag_schema_id=tag_schema_id,
            tag_schema_version=tag_schema_version,
            tags=(),
            episode_outcome=EpisodeOutcome.SUCCESS,
            operations=(),
        )
        initial_revision = AnnotationRevision(
            task_id=task_id,
            revision=0,
            parent_revision=None,
            author_id="system",
            client_mutation_id="initial",
            base_lance_version=resolved_lance_version,
            data_ref=data_ref,
            tag_schema_id=tag_schema_id,
            tag_schema_version=tag_schema_version,
            tags=(),
            episode_outcome=EpisodeOutcome.SUCCESS,
            operations=(),
            content_hash=initial_hash,
            created_at=now,
        )
        task = AnnotationTask(
            task_id=task_id,
            project_id=project_id,
            region_code=region_code,
            dataset_id=dataset_id,
            dataset_version=dataset_version,
            base_lance_version=resolved_lance_version,
            data_ref=data_ref,
            base_step_count=base_step_count,
            tag_schema_id=tag_schema_id,
            tag_schema_version=tag_schema_version,
            rollout_id=rollout_id,
            task_kind=task_kind,
            creation_source=creation_source,
            source_workflow_id=source_workflow_id,
            current_revision=0,
            state_version=0,
            status=AnnotationStatus.DRAFT,
            etag=annotation_etag(task_id, 0, 0),
            created_at=now,
            updated_at=now,
        )
        persisted = self._repository.create(
            AnnotationAggregate(task=task, revisions=(initial_revision,))
        )
        persisted_task = persisted.task
        if (
            persisted_task.task_id,
            persisted_task.project_id,
            persisted_task.region_code,
            persisted_task.dataset_id,
            persisted_task.dataset_version,
            persisted_task.base_lance_version,
            persisted_task.data_ref,
            persisted_task.base_step_count,
            persisted_task.tag_schema_id,
            persisted_task.tag_schema_version,
            persisted_task.rollout_id,
            persisted_task.task_kind,
            persisted_task.creation_source,
            persisted_task.source_workflow_id,
        ) != (
            task_id,
            project_id,
            region_code,
            dataset_id,
            dataset_version,
            resolved_lance_version,
            data_ref,
            base_step_count,
            tag_schema_id,
            tag_schema_version,
            rollout_id,
            task_kind,
            creation_source,
            source_workflow_id,
        ):
            raise AnnotationClaimConflictError(
                "the task ID or rollout already describes another annotation target"
            )
        return persisted_task

    def claim(self, task_id: str, actor: ActorContext) -> AnnotationTask:
        while True:
            aggregate = self._required_aggregate(task_id)
            self._authorize(aggregate.task, actor, capability="annotation_task.claim")
            identity = self._identity(actor, aggregate.task.project_id)
            task = aggregate.task
            if task.assignee_id == identity.actor_id:
                return task
            if (
                task.assignee_id is not None
                and "annotation_task.assign" not in identity.capabilities
            ):
                raise AnnotationClaimConflictError("annotation task is already claimed")
            updated = self._next_task(task, assignee_id=identity.actor_id)
            replacement = AnnotationAggregate(
                task=updated,
                revisions=aggregate.revisions,
                reviews=aggregate.reviews,
                mutations=aggregate.mutations,
                submissions=aggregate.submissions,
                submission_mutations=aggregate.submission_mutations,
            )
            if self._repository.compare_and_swap(
                replacement, expected_state_version=task.state_version
            ):
                return updated

    def save_draft(
        self,
        task_id: str,
        actor: ActorContext,
        operations: Sequence[AnnotationOperation],
        *,
        tags: Sequence[AnnotationTag] | None = None,
        episode_outcome: EpisodeOutcome | None = None,
        expected_revision: int,
        if_match: str,
        client_mutation_id: str,
        origin: RevisionOrigin = RevisionOrigin.ANNOTATION,
    ) -> AnnotationRevision:
        if not client_mutation_id.strip():
            raise AnnotationMutationConflictError("client_mutation_id is required")
        while True:
            aggregate = self._required_aggregate(task_id)
            self._authorize(aggregate.task, actor, capability="annotation.save")
            identity = self._identity(actor, aggregate.task.project_id)
            self._require_assignee(aggregate.task, identity)
            inherited_tags = (
                aggregate.revisions[expected_revision].tags
                if 0 <= expected_revision < len(aggregate.revisions)
                else ()
            )
            resolved_tags = tuple(tags) if tags is not None else inherited_tags
            inherited_outcome = (
                aggregate.revisions[expected_revision].episode_outcome
                if 0 <= expected_revision < len(aggregate.revisions)
                else EpisodeOutcome.UNMARKED
            )
            resolved_outcome = (
                EpisodeOutcome(episode_outcome) if episode_outcome is not None
                else inherited_outcome
            )
            fingerprint = _fingerprint_save(
                actor_id=identity.actor_id,
                operations=operations,
                tags=resolved_tags,
                episode_outcome=resolved_outcome,
                expected_revision=expected_revision,
                if_match=if_match,
            )

            replay = next(
                (
                    record
                    for record in aggregate.mutations
                    if record.client_mutation_id == client_mutation_id
                ),
                None,
            )
            if replay is not None:
                if replay.request_fingerprint != fingerprint:
                    raise AnnotationMutationConflictError(
                        "client_mutation_id was reused with a different request"
                    )
                return aggregate.revisions[replay.result_revision]

            self._check_version(aggregate.task, expected_revision, if_match)
            self._validate_operations(aggregate, operations)
            self._validate_tag_content(
                aggregate.task,
                tags=resolved_tags,
                operations=operations,
            )
            revision_number = aggregate.task.current_revision + 1
            now = self._clock()
            cumulative_operations = tuple(
                operation
                for saved_revision in aggregate.revisions
                for operation in saved_revision.operations
            ) + tuple(operations)
            revision = AnnotationRevision(
                task_id=task_id,
                revision=revision_number,
                parent_revision=aggregate.task.current_revision,
                author_id=identity.actor_id,
                client_mutation_id=client_mutation_id,
                base_lance_version=aggregate.task.base_lance_version,
                data_ref=aggregate.task.data_ref,
                tag_schema_id=aggregate.task.tag_schema_id,
                tag_schema_version=aggregate.task.tag_schema_version,
                tags=resolved_tags,
                episode_outcome=resolved_outcome,
                operations=tuple(operations),
                origin=origin,
                content_hash=revision_content_hash(
                    base_lance_version=aggregate.task.base_lance_version,
                    data_ref=aggregate.task.data_ref,
                    tag_schema_id=aggregate.task.tag_schema_id,
                    tag_schema_version=aggregate.task.tag_schema_version,
                    tags=resolved_tags,
                    episode_outcome=resolved_outcome,
                    operations=cumulative_operations,
                ),
                created_at=now,
            )
            updated = self._next_task(
                aggregate.task,
                current_revision=revision_number,
                status=AnnotationStatus.DRAFT,
                submitted_revision=None,
                submitted_by=None,
                current_submission_id=None,
                approved_revision=None,
                approved_review_id=None,
                updated_at=now,
            )
            mutation = AnnotationMutationRecord(
                task_id=task_id,
                client_mutation_id=client_mutation_id,
                actor_id=identity.actor_id,
                request_fingerprint=fingerprint,
                expected_revision=expected_revision,
                request_etag=if_match,
                result_revision=revision_number,
                result_etag=updated.etag,
                created_at=now,
            )
            replacement = AnnotationAggregate(
                task=updated,
                revisions=(*aggregate.revisions, revision),
                reviews=aggregate.reviews,
                mutations=(*aggregate.mutations, mutation),
                submissions=aggregate.submissions,
                submission_mutations=aggregate.submission_mutations,
            )
            if self._repository.compare_and_swap(
                replacement,
                expected_state_version=aggregate.task.state_version,
            ):
                return revision

    def restore_revision(
        self,
        task_id: str,
        actor: ActorContext,
        *,
        target_revision: int,
        expected_revision: int,
        if_match: str,
        client_mutation_id: str,
    ) -> AnnotationRevision:
        """Append a new data revision whose effective Tags/ranges equal an older one.

        A restore never rewrites the chosen historic revision.  It computes the
        interval delta from the current revision, then delegates to the normal
        CAS/idempotent save path with the historic full Tag set.  Thus each
        task/rollout retains a complete, reviewable data-version lineage.
        """

        aggregate = self._required_aggregate(task_id)
        self._authorize(aggregate.task, actor, capability="annotation.save")
        identity = self._identity(actor, aggregate.task.project_id)
        self._require_assignee(aggregate.task, identity)
        replay = next(
            (
                record
                for record in aggregate.mutations
                if record.client_mutation_id == client_mutation_id
            ),
            None,
        )
        if replay is not None:
            restored = aggregate.revisions[replay.result_revision]
            if restored.origin is not RevisionOrigin.ANNOTATION_RESTORE:
                raise AnnotationMutationConflictError(
                    "client_mutation_id was already used for a non-restore revision"
                )
            return self.save_draft(
                task_id,
                actor,
                restored.operations,
                tags=restored.tags,
                episode_outcome=restored.episode_outcome,
                expected_revision=expected_revision,
                if_match=if_match,
                client_mutation_id=client_mutation_id,
                origin=RevisionOrigin.ANNOTATION_RESTORE,
            )
        self._check_version(aggregate.task, expected_revision, if_match)
        if aggregate.task.status not in {
            AnnotationStatus.DRAFT,
            AnnotationStatus.NEEDS_REVISION,
            AnnotationStatus.REJECTED,
        }:
            raise InvalidAnnotationStateError(f"cannot restore from {aggregate.task.status.value}")
        if target_revision < 0 or target_revision >= aggregate.task.current_revision:
            raise AnnotationRestoreTargetError(
                "target_revision must identify an earlier immutable revision",
                details={
                    "current_revision": aggregate.task.current_revision,
                    "target_revision": target_revision,
                },
            )

        target = aggregate.revisions[target_revision]
        current_ranges = normalize_operations(aggregate.revisions, aggregate.task.current_revision)
        target_ranges = normalize_operations(aggregate.revisions, target_revision)
        restore_ranges = _interval_difference(current_ranges, target_ranges)
        exclude_ranges = _interval_difference(target_ranges, current_ranges)
        operation_specs = (
            *((OperationKind.RESTORE, start, end) for start, end in restore_ranges),
            *((OperationKind.EXCLUDE, start, end) for start, end in exclude_ranges),
        )
        operations = tuple(
            AnnotationOperation(
                operation_id=(f"restore:{client_mutation_id}:{kind.value.lower()}:{index}"),
                kind=kind,
                start_step=start,
                end_step=end,
                reason=f"Restore immutable annotation revision {target_revision}",
            )
            for index, (kind, start, end) in enumerate(operation_specs)
        )
        return self.save_draft(
            task_id,
            actor,
            operations,
            tags=target.tags,
            episode_outcome=target.episode_outcome,
            expected_revision=expected_revision,
            if_match=if_match,
            client_mutation_id=client_mutation_id,
            origin=RevisionOrigin.ANNOTATION_RESTORE,
        )

    def submit(
        self,
        task_id: str,
        actor: ActorContext,
        *,
        expected_revision: int,
        if_match: str,
        idempotency_key: str | None = None,
        submission_kind: SubmissionKind = SubmissionKind.ANNOTATION,
        reason: str = "",
    ) -> AnnotationTask:
        task = self._required_aggregate(task_id).task
        resolved_key = idempotency_key or (
            f"compat-submit:{task_id}:{expected_revision}:"
            f"{self._identity(actor, task.project_id).actor_id}"
        )
        self.submit_for_review(
            task_id,
            actor,
            expected_revision=expected_revision,
            if_match=if_match,
            idempotency_key=resolved_key,
            submission_kind=submission_kind,
            reason=reason,
        )
        return self._required_aggregate(task_id).task

    def submit_for_review(
        self,
        task_id: str,
        actor: ActorContext,
        *,
        expected_revision: int,
        if_match: str,
        idempotency_key: str,
        submission_kind: SubmissionKind = SubmissionKind.ANNOTATION,
        reason: str = "",
    ) -> AnnotationSubmission:
        if not idempotency_key.strip():
            raise AnnotationIdempotencyConflictError("Idempotency-Key is required")
        normalized_reason = reason.strip()
        while True:
            aggregate = self._required_aggregate(task_id)
            self._authorize(aggregate.task, actor, capability="annotation.submit")
            identity = self._identity(actor, aggregate.task.project_id)
            self._require_assignee(aggregate.task, identity)
            if expected_revision < 0 or expected_revision >= len(aggregate.revisions):
                raise AnnotationConflictError("submitted revision does not exist")
            revision = aggregate.revisions[expected_revision]
            fingerprint = _fingerprint_submit(
                actor_id=identity.actor_id,
                task_id=task_id,
                revision=revision,
                if_match=if_match,
                submission_kind=submission_kind.value,
                reason=normalized_reason,
            )
            replay = next(
                (
                    record
                    for record in aggregate.submission_mutations
                    if record.idempotency_key == idempotency_key
                ),
                None,
            )
            if replay is not None:
                if replay.request_fingerprint != fingerprint:
                    raise AnnotationIdempotencyConflictError(
                        "Idempotency-Key was reused with a different submit request"
                    )
                return next(
                    submission
                    for submission in aggregate.submissions
                    if submission.submission_id == replay.submission_id
                )
            self._check_version(aggregate.task, expected_revision, if_match)
            if aggregate.task.status not in {
                AnnotationStatus.DRAFT,
                AnnotationStatus.NEEDS_REVISION,
                AnnotationStatus.REJECTED,
            }:
                raise InvalidAnnotationStateError(
                    f"cannot submit from {aggregate.task.status.value}"
                )
            if submission_kind is SubmissionKind.DELETE_DATA:
                if aggregate.task.data_ref is None:
                    raise InvalidAnnotationStateError(
                        "仅支持对已绑定固定 Episode 数据的标注任务提交删除审核"
                    )
                checks = tuple(
                    AnnotationReviewCheck(
                        kind=kind,
                        status=ReviewCheckStatus.PASS,
                        evidence="Deletion review submission",
                    )
                    for kind in ReviewCheckKind
                )
            else:
                checks = self._review_checks(aggregate, revision)
            now = self._clock()
            submission = AnnotationSubmission(
                submission_id=self._id_factory(),
                task_id=task_id,
                episode_version=len(aggregate.submissions) + 1,
                revision=revision.revision,
                submitted_by=identity.actor_id,
                base_lance_version=aggregate.task.base_lance_version,
                data_ref=aggregate.task.data_ref,
                tag_schema_id=aggregate.task.tag_schema_id,
                tag_schema_version=aggregate.task.tag_schema_version,
                tag_schema_hash=self._schema_for_task(aggregate.task).content_hash,
                revision_content_hash=revision.content_hash,
                submission_kind=submission_kind,
                submission_reason=normalized_reason,
                checks=checks,
                created_at=now,
            )
            updated = self._next_task(
                aggregate.task,
                status=AnnotationStatus.SUBMITTED,
                submitted_revision=aggregate.task.current_revision,
                submitted_by=identity.actor_id,
                current_submission_id=submission.submission_id,
                current_submission_kind=submission_kind,
                approved_revision=None,
                approved_review_id=None,
                updated_at=now,
            )
            mutation = AnnotationSubmissionMutationRecord(
                task_id=task_id,
                idempotency_key=idempotency_key,
                actor_id=identity.actor_id,
                request_fingerprint=fingerprint,
                submission_id=submission.submission_id,
                result_etag=updated.etag,
                created_at=now,
            )
            replacement = AnnotationAggregate(
                task=updated,
                revisions=aggregate.revisions,
                reviews=aggregate.reviews,
                mutations=aggregate.mutations,
                submissions=(*aggregate.submissions, submission),
                submission_mutations=(*aggregate.submission_mutations, mutation),
            )
            if self._repository.compare_and_swap(
                replacement,
                expected_state_version=aggregate.task.state_version,
            ):
                return submission

    def review(
        self,
        task_id: str,
        actor: ActorContext,
        decision: ReviewDecision,
        *,
        revision: int,
        if_match: str,
        submission_id: str | None = None,
        comment: str = "",
    ) -> AnnotationApprovedV1 | None:
        while True:
            aggregate = self._required_aggregate(task_id)
            self._authorize(aggregate.task, actor, capability="annotation.review")
            identity = self._identity(actor, aggregate.task.project_id)
            task = aggregate.task
            if task.status is not AnnotationStatus.SUBMITTED:
                raise InvalidAnnotationStateError("only a submitted revision may be reviewed")
            resolved_submission_id = submission_id or task.current_submission_id
            if (
                revision != task.submitted_revision
                or resolved_submission_id != task.current_submission_id
                or if_match != task.etag
            ):
                raise AnnotationConflictError(
                    "review does not target the current submitted revision",
                    details={
                        "current_revision": task.current_revision,
                        "current_etag": task.etag,
                    },
                )
            submission = next(
                (
                    item
                    for item in aggregate.submissions
                    if item.submission_id == resolved_submission_id
                ),
                None,
            )
            if submission is None:
                raise InvalidAnnotationStateError("reviewable submission snapshot is missing")
            if (
                submission.revision != revision
                or submission.base_lance_version != task.base_lance_version
                or submission.data_ref != task.data_ref
                or submission.tag_schema_id != task.tag_schema_id
                or submission.tag_schema_version != task.tag_schema_version
                or submission.revision_content_hash != aggregate.revisions[revision].content_hash
            ):
                raise AnnotationConflictError(
                    "review input no longer matches its fixed data/Schema revision"
                )
            if identity.actor_id == task.submitted_by:
                if self._self_review_policy is SelfReviewPolicy.UNCONFIRMED:
                    raise AnnotationPolicyUnconfirmedError(
                        "OPEN-08 is unresolved; self-review has no configured policy"
                    )
                if self._self_review_policy is SelfReviewPolicy.DENY:
                    raise AnnotationPermissionError(
                        "configured review policy forbids reviewing your own revision"
                    )

            is_delete_submission = submission.submission_kind is SubmissionKind.DELETE_DATA
            if decision is ReviewDecision.APPROVE and not is_delete_submission:
                self._review_checks(aggregate, aggregate.revisions[revision])
            now = self._clock()
            review = AnnotationReview(
                review_id=self._id_factory(),
                submission_id=submission.submission_id,
                task_id=task_id,
                revision=revision,
                reviewer_id=identity.actor_id,
                data_ref=task.data_ref,
                decision=decision,
                checked_kinds=tuple(check.kind for check in submission.checks),
                comment=comment,
                created_at=now,
            )
            if is_delete_submission and decision is ReviewDecision.APPROVE:
                next_status = AnnotationStatus.REJECTED
                approved_revision = None
                approved_review_id = None
            else:
                status_by_decision = {
                    ReviewDecision.APPROVE: AnnotationStatus.APPROVED,
                    ReviewDecision.NEEDS_REVISION: AnnotationStatus.NEEDS_REVISION,
                    ReviewDecision.REJECT: AnnotationStatus.REJECTED,
                }
                next_status = status_by_decision[decision]
                approved_revision = revision if decision is ReviewDecision.APPROVE else None
                approved_review_id = (
                    review.review_id if decision is ReviewDecision.APPROVE else None
                )
            updated = self._next_task(
                task,
                status=next_status,
                approved_revision=approved_revision,
                approved_review_id=approved_review_id,
                updated_at=now,
            )
            replacement = AnnotationAggregate(
                task=updated,
                revisions=aggregate.revisions,
                reviews=(*aggregate.reviews, review),
                mutations=aggregate.mutations,
                submissions=aggregate.submissions,
                submission_mutations=aggregate.submission_mutations,
            )
            if self._repository.compare_and_swap(
                replacement, expected_state_version=task.state_version
            ):
                if decision is not ReviewDecision.APPROVE or is_delete_submission:
                    return None
                return self._approval_from(replacement, review)


class InMemoryAnnotationService(AnnotationService):
    """Executable fake with the same CAS and append-only rules as PostgreSQL."""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] = utc_now,
        id_factory: Callable[[], str] = lambda: str(uuid4()),
        self_review_policy: SelfReviewPolicy = SelfReviewPolicy.DENY,
        allowed_tags: tuple[str, ...] = (),
    ) -> None:
        super().__init__(
            InMemoryAnnotationRepository(allowed_tags=allowed_tags),
            clock=clock,
            id_factory=id_factory,
            self_review_policy=self_review_policy,
        )
