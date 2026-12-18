"""Read queries, validation, and authorization mixin for AnnotationService."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import suppress
from datetime import datetime
from typing import TYPE_CHECKING

from hc_data_platform.core.context import current_request_context
from hc_data_platform.core.errors import ProblemException, problem
from hc_data_platform.core.pagination import PageInfo
from hc_data_platform.security import AuthContext, ScopeGuard

from ..models import (
    AnnotationActor,
    AnnotationApprovedV1,
    AnnotationCurrent,
    AnnotationDraft,
    AnnotationHistory,
    AnnotationOperation,
    AnnotationReview,
    AnnotationReviewCheck,
    AnnotationRevision,
    AnnotationRevisionThreadPage,
    AnnotationStatus,
    AnnotationSubmission,
    AnnotationTag,
    AnnotationTask,
    ExclusionRange,
    ReviewCheckKind,
    RevisionOrigin,
    TagSchemaVersion,
)
from ..ports import ActorContext, AnnotationAggregate, AnnotationRepositoryPort
from ..validation import (
    TagValidationIssue,
    default_flat_schema,
    revision_content_hash,
    validate_tag_revision,
)
from .errors import (
    AnnotationConflictError,
    AnnotationMutationConflictError,
    AnnotationNotFoundError,
    AnnotationPermissionError,
    AnnotationValidationError,
    InvalidAnnotationStateError,
    annotation_etag,
    normalize_operations,
)

if TYPE_CHECKING:
    from ..ports import AnnotationRepositoryPort, AutoAnnotationProvider


class _AnnotationQueryMixin:
    _repo: AnnotationRepositoryPort
    _auto: AutoAnnotationProvider

    def get_tag_schema_version(
        self,
        *,
        project_id: str,
        schema_id: str,
        version: int,
        actor: ActorContext,
    ) -> TagSchemaVersion:
        self._authorize_project(project_id, actor, capability="data_schema.read")
        schema = self._schema_for(project_id, schema_id, version)
        if schema.project_id != project_id:
            raise AnnotationNotFoundError("Tag Schema version does not exist")
        return schema

    def list_tag_schema_versions(
        self, *, project_id: str, schema_id: str, actor: ActorContext
    ) -> tuple[TagSchemaVersion, ...]:
        self._authorize_project(project_id, actor, capability="data_schema.read")
        if schema_id == "default-flat":
            return (default_flat_schema(project_id),)
        return self._repository.list_tag_schema_versions(project_id=project_id, schema_id=schema_id)

    def read_task(self, task_id: str, actor: ActorContext) -> AnnotationTask:
        task = self._required_task(task_id)
        self._authorize(task, actor, capability=self._READ_CAPABILITY)
        return task

    def get_task(self, task_id: str, actor: ActorContext | None = None) -> AnnotationTask:
        """Read a task; passing an actor enforces the public read authorization contract."""

        task = self._required_task(task_id)
        if actor is not None:
            self._authorize(task, actor, capability=self._READ_CAPABILITY)
        return task

    def get_current(self, task_id: str, actor: ActorContext) -> AnnotationCurrent:
        task = self.read_task(task_id, actor)
        return AnnotationCurrent(
            task_id=task.task_id,
            current_revision=task.current_revision,
            state_version=task.state_version,
            status=task.status,
            submitted_revision=task.submitted_revision,
            submitted_by=task.submitted_by,
            current_submission_id=task.current_submission_id,
            approved_revision=task.approved_revision,
            approved_review_id=task.approved_review_id,
            etag=task.etag,
            updated_at=task.updated_at,
        )

    def get_draft(self, task_id: str, actor: ActorContext) -> AnnotationDraft:
        aggregate = self._required_aggregate(task_id)
        self._authorize(aggregate.task, actor, capability=self._READ_CAPABILITY)
        self._require_assignee(
            aggregate.task,
            self._identity(actor, aggregate.task.project_id),
        )
        revision = aggregate.revisions[aggregate.task.current_revision]
        return AnnotationDraft(
            task_id=task_id,
            revision=revision.revision,
            author_id=revision.author_id,
            client_mutation_id=revision.client_mutation_id,
            base_lance_version=aggregate.task.base_lance_version,
            data_ref=aggregate.task.data_ref,
            base_step_count=aggregate.task.base_step_count,
            tag_schema_id=aggregate.task.tag_schema_id,
            tag_schema_version=aggregate.task.tag_schema_version,
            tags=revision.tags,
            episode_outcome=revision.episode_outcome,
            operations=revision.operations,
            effective_exclusions=normalize_operations(
                aggregate.revisions, aggregate.task.current_revision
            ),
            etag=aggregate.task.etag,
            updated_at=aggregate.task.updated_at,
        )

    def get_revision(
        self, task_id: str, revision: int, actor: ActorContext | None = None
    ) -> AnnotationRevision:
        aggregate = self._required_aggregate(task_id)
        if actor is not None:
            self._authorize(aggregate.task, actor, capability=self._READ_CAPABILITY)
        if revision < 0 or revision >= len(aggregate.revisions):
            raise AnnotationNotFoundError("the requested annotation revision does not exist")
        return aggregate.revisions[revision]

    def list_revisions(
        self, task_id: str, actor: ActorContext | None = None
    ) -> tuple[AnnotationRevision, ...]:
        aggregate = self._required_aggregate(task_id)
        if actor is not None:
            self._authorize(aggregate.task, actor, capability=self._READ_CAPABILITY)
        return aggregate.revisions

    def list_reviews(
        self, task_id: str, actor: ActorContext | None = None
    ) -> tuple[AnnotationReview, ...]:
        aggregate = self._required_aggregate(task_id)
        if actor is not None:
            self._authorize(aggregate.task, actor, capability=self._READ_CAPABILITY)
        return aggregate.reviews

    def get_history(self, task_id: str, actor: ActorContext) -> AnnotationHistory:
        aggregate = self._required_aggregate(task_id)
        self._authorize(aggregate.task, actor, capability=self._READ_CAPABILITY)
        return AnnotationHistory(
            task=aggregate.task,
            revisions=aggregate.revisions,
            submissions=aggregate.submissions,
            reviews=aggregate.reviews,
        )

    def get_bound_tag_schema(self, task_id: str, actor: ActorContext) -> TagSchemaVersion:
        """Read the pinned interpretation of a permitted task, without project-wide access."""
        task = self.read_task(task_id, actor)
        return self._schema_for_task(task)

    def get_submission(
        self, task_id: str, submission_id: str, actor: ActorContext
    ) -> AnnotationSubmission:
        aggregate = self._required_aggregate(task_id)
        self._authorize(aggregate.task, actor, capability=self._READ_CAPABILITY)
        submission = next(
            (item for item in aggregate.submissions if item.submission_id == submission_id),
            None,
        )
        if submission is None:
            raise AnnotationNotFoundError("annotation submission does not exist")
        return submission

    def list_submissions(
        self, task_id: str, actor: ActorContext
    ) -> tuple[AnnotationSubmission, ...]:
        aggregate = self._required_aggregate(task_id)
        self._authorize(aggregate.task, actor, capability=self._READ_CAPABILITY)
        return aggregate.submissions

    def list_tasks(
        self,
        *,
        project_id: str,
        actor: ActorContext,
        status: AnnotationStatus | None = None,
        assignee_id: str | None = None,
        collection_task_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[AnnotationTask, ...]:
        self._authorize_project(project_id, actor, capability=self._READ_CAPABILITY)
        return self._repository.list_task_rows(
            project_id,
            status,
            assignee_id=assignee_id,
            collection_task_id=collection_task_id,
            limit=limit,
            offset=offset,
        )

    def list_revision_threads(
        self,
        *,
        project_id: str,
        region_code: str,
        actor: ActorContext,
        request_id: str,
        status: AnnotationStatus | None = None,
        origin: RevisionOrigin | None = None,
        after: str | None = None,
        limit: int = 25,
    ) -> AnnotationRevisionThreadPage:
        """Return a bounded, scope-bound revision-thread page.

        The cursor carries the selected scope, caller identity, capability revision,
        filters, and an ``updated_at`` snapshot.  It cannot be replayed after a
        privilege change or across a different project/region query.
        """

        self._authorize_project(
            project_id,
            actor,
            capability=self._READ_CAPABILITY,
            region_code=region_code,
        )
        identity = self._identity(actor, project_id)
        capability_revision = actor.capability_revision if isinstance(actor, AuthContext) else 0
        snapshot_at = self._clock()
        after_updated_at: datetime | None = None
        after_task_id: str | None = None
        if after is not None:
            payload = self._cursor.decode(after)
            expected = {
                "kind": "annotation-revision-thread-page",
                "project_id": project_id,
                "region_code": region_code,
                "subject_id": identity.actor_id,
                "capability_revision": capability_revision,
                "status": None if status is None else status.value,
                "origin": None if origin is None else origin.value,
            }
            if any(payload.get(key) != value for key, value in expected.items()):
                raise problem(
                    status=400,
                    code="INVALID_CURSOR",
                    title="Invalid pagination cursor",
                    detail="The cursor does not match the selected annotation revision query.",
                )
            snapshot_at = self._cursor_datetime(payload, "snapshot_at")
            after_updated_at = self._cursor_datetime(payload, "updated_at")
            after_task_id = payload.get("task_id")
            if not isinstance(after_task_id, str) or not after_task_id:
                raise problem(
                    status=400,
                    code="INVALID_CURSOR",
                    title="Invalid pagination cursor",
                    detail="The cursor does not contain a valid revision-thread position.",
                )

        records = self._repository.list_revision_threads(
            project_id=project_id,
            region_code=region_code,
            status=status,
            origin=origin,
            snapshot_at=snapshot_at,
            after_updated_at=after_updated_at,
            after_task_id=after_task_id,
            limit=limit + 1,
        )
        visible = records[:limit]
        has_next = len(records) > limit
        self._repository.append_revision_thread_list_audit(
            project_id=project_id,
            region_code=region_code,
            actor_id=identity.actor_id,
            request_id=request_id,
            status=status,
            origin=origin,
            limit=limit,
        )
        end_cursor = (
            self._cursor.encode(
                {
                    "kind": "annotation-revision-thread-page",
                    "project_id": project_id,
                    "region_code": region_code,
                    "subject_id": identity.actor_id,
                    "capability_revision": capability_revision,
                    "status": None if status is None else status.value,
                    "origin": None if origin is None else origin.value,
                    "snapshot_at": snapshot_at.isoformat(),
                    "updated_at": visible[-1].updated_at.isoformat(),
                    "task_id": visible[-1].task_id,
                }
            )
            if visible and has_next
            else None
        )
        return AnnotationRevisionThreadPage(
            items=visible,
            page_info=PageInfo(
                has_next_page=has_next,
                has_previous_page=after is not None,
                start_cursor=None,
                end_cursor=end_cursor,
            ),
            snapshot_at=snapshot_at,
        )

    def effective_exclusions(
        self,
        task_id: str,
        *,
        revision: int | None = None,
        actor: ActorContext | None = None,
    ) -> tuple[ExclusionRange, ...]:
        aggregate = self._required_aggregate(task_id)
        if actor is not None:
            self._authorize(aggregate.task, actor, capability=self._READ_CAPABILITY)
        selected = aggregate.task.current_revision if revision is None else revision
        return normalize_operations(aggregate.revisions, selected)

    def approved_snapshot(
        self, *, project_id: str, rollout_id: str, actor: ActorContext
    ) -> AnnotationApprovedV1:
        """Authorized publishing read; only Publisher/Admin can consume it."""

        aggregate = self._repository.find_by_rollout(project_id=project_id, rollout_id=rollout_id)
        if aggregate is None:
            raise AnnotationNotFoundError("annotation task does not exist in this project")
        self._authorize(aggregate.task, actor, capability="dataset_version.publish")
        return self._current_approval(aggregate)

    def get_approved_revision(
        self, *, project_id: str, rollout_id: str
    ) -> AnnotationApprovedV1 | None:
        """Trusted service-to-service port consumed by the publishing module."""

        aggregate = self._repository.find_by_rollout(project_id=project_id, rollout_id=rollout_id)
        if aggregate is None or aggregate.task.status is not AnnotationStatus.APPROVED:
            return None
        return self._current_approval(aggregate)

    def _current_approval(self, aggregate: AnnotationAggregate) -> AnnotationApprovedV1:
        review_id = aggregate.task.approved_review_id
        revision = aggregate.task.approved_revision
        if (
            aggregate.task.status is not AnnotationStatus.APPROVED
            or review_id is None
            or revision is None
        ):
            raise InvalidAnnotationStateError("task has no currently approved revision")
        review = next(
            (saved for saved in aggregate.reviews if saved.review_id == review_id),
            None,
        )
        if review is None or review.revision != revision:
            raise InvalidAnnotationStateError("approved review pointer is inconsistent")
        return self._approval_from(aggregate, review)

    @staticmethod
    def _approval_from(
        aggregate: AnnotationAggregate, review: AnnotationReview
    ) -> AnnotationApprovedV1:
        task = aggregate.task
        return AnnotationApprovedV1(
            project_id=task.project_id,
            dataset_id=task.dataset_id,
            dataset_version=task.dataset_version,
            rollout_id=task.rollout_id,
            task_id=task.task_id,
            annotation_revision=review.revision,
            submission_id=review.submission_id,
            base_lance_version=task.base_lance_version,
            data_ref=task.data_ref,
            tag_schema_id=task.tag_schema_id,
            tag_schema_version=task.tag_schema_version,
            revision_content_hash=aggregate.revisions[review.revision].content_hash,
            review_id=review.review_id,
            reviewer_id=review.reviewer_id,
            excluded_ranges=normalize_operations(aggregate.revisions, review.revision),
            episode_outcome=aggregate.revisions[review.revision].episode_outcome,
            approved_at=review.created_at,
        )

    def _schema_for(self, project_id: str, schema_id: str, version: int) -> TagSchemaVersion:
        if schema_id == "default-flat" and version == 1:
            return default_flat_schema(project_id)
        schema = self._repository.get_tag_schema_version(schema_id=schema_id, version=version)
        if schema is None or schema.project_id != project_id:
            raise AnnotationNotFoundError("pinned Tag Schema version does not exist")
        return schema

    def _schema_for_task(self, task: AnnotationTask) -> TagSchemaVersion:
        return self._schema_for(task.project_id, task.tag_schema_id, task.tag_schema_version)

    def _validate_tag_content(
        self,
        task: AnnotationTask,
        *,
        tags: Sequence[AnnotationTag],
        operations: Sequence[AnnotationOperation],
    ) -> tuple[AnnotationReviewCheck, ...]:
        try:
            return validate_tag_revision(
                schema=self._schema_for_task(task),
                allowed_tags=task.allowed_tags or (),
                base_step_count=task.base_step_count,
                tags=tags,
                operations=operations,
            )
        except TagValidationIssue as exc:
            raise AnnotationValidationError(
                exc.message,
                details={"check": exc.kind.value},
            ) from exc

    def _review_checks(
        self, aggregate: AnnotationAggregate, revision: AnnotationRevision
    ) -> tuple[AnnotationReviewCheck, ...]:
        cumulative_operations = tuple(
            operation
            for saved_revision in aggregate.revisions[: revision.revision + 1]
            for operation in saved_revision.operations
        )
        checks = self._validate_tag_content(
            aggregate.task,
            tags=revision.tags,
            operations=cumulative_operations,
        )
        expected_hash = revision_content_hash(
            base_lance_version=aggregate.task.base_lance_version,
            data_ref=aggregate.task.data_ref,
            tag_schema_id=aggregate.task.tag_schema_id,
            tag_schema_version=aggregate.task.tag_schema_version,
            tags=revision.tags,
            episode_outcome=revision.episode_outcome,
            operations=cumulative_operations,
        )
        if revision.content_hash != expected_hash:
            raise AnnotationValidationError(
                "annotation revision content hash does not match the review snapshot",
                details={"check": ReviewCheckKind.SCHEMA_VERSION.value},
            )
        return checks

    def _required_task(self, task_id: str) -> AnnotationTask:
        get_task = getattr(self._repository, 'get_task', None)
        if callable(get_task):
            task = get_task(task_id)
            if task is None:
                raise AnnotationNotFoundError("annotation task does not exist")
            return task
        return self._required_aggregate(task_id).task

    def _required_aggregate(self, task_id: str) -> AnnotationAggregate:
        aggregate = self._repository.get(task_id)
        if aggregate is None:
            raise AnnotationNotFoundError("annotation task does not exist")
        return aggregate

    def _next_task(self, task: AnnotationTask, **changes: object) -> AnnotationTask:
        state_version = task.state_version + 1
        changed_revision = changes.get("current_revision", task.current_revision)
        if not isinstance(changed_revision, int):
            raise TypeError("current_revision must be an integer")
        revision = changed_revision
        changes.setdefault("state_version", state_version)
        changes.setdefault("updated_at", self._clock())
        changes.setdefault("etag", annotation_etag(task.task_id, revision, state_version))
        return task.model_copy(update=changes)

    @staticmethod
    def _identity(actor: ActorContext, project_id: str | None = None) -> AnnotationActor:
        if isinstance(actor, AuthContext):
            return AnnotationActor.from_auth(actor, project_id)
        return actor

    def _authorize(self, task: AnnotationTask, actor: ActorContext, *, capability: str) -> None:
        self._authorize_project(
            task.project_id,
            actor,
            capability=capability,
            region_code=task.region_code,
        )

    @staticmethod
    def _authorize_project(
        project_id: str,
        actor: ActorContext,
        *,
        capability: str,
        region_code: str | None = None,
    ) -> None:
        if isinstance(actor, AuthContext):
            try:
                organization_id = None
                if actor.organization_scope_triples:
                    with suppress(RuntimeError):
                        organization_id = current_request_context().organization_id
                    if organization_id is None:
                        raise AnnotationPermissionError("an organization scope must be selected")
                ScopeGuard.require(actor, project_id, region_code, organization_id)
                actor.require_capability(capability, project_id, organization_id)
            except ProblemException as exc:
                raise AnnotationPermissionError(exc.problem.detail) from exc
            return
        if project_id not in actor.project_ids:
            raise AnnotationPermissionError("actor is outside the task project scope")
        if capability not in actor.capabilities:
            raise AnnotationPermissionError(f"the {capability!r} capability is required")

    @staticmethod
    def _require_assignee(task: AnnotationTask, actor: AnnotationActor) -> None:
        if (
            task.assignee_id != actor.actor_id
            and "annotation_task.assign" not in actor.capabilities
        ):
            raise AnnotationPermissionError("only the assignee may edit or submit")

    @staticmethod
    def _check_version(task: AnnotationTask, expected_revision: int, if_match: str) -> None:
        if expected_revision != task.current_revision or if_match != task.etag:
            raise AnnotationConflictError(
                "expected_revision or If-Match is stale",
                details={
                    "current_revision": task.current_revision,
                    "current_etag": task.etag,
                },
            )

    @staticmethod
    def _cursor_datetime(payload: dict[str, object], key: str) -> datetime:
        value = payload.get(key)
        if not isinstance(value, str):
            raise problem(
                status=400,
                code="INVALID_CURSOR",
                title="Invalid pagination cursor",
                detail="The cursor does not contain a valid revision-thread timestamp.",
            )
        try:
            result = datetime.fromisoformat(value)
        except ValueError as exc:
            raise problem(
                status=400,
                code="INVALID_CURSOR",
                title="Invalid pagination cursor",
                detail="The cursor does not contain a valid revision-thread timestamp.",
            ) from exc
        if result.tzinfo is None:
            raise problem(
                status=400,
                code="INVALID_CURSOR",
                title="Invalid pagination cursor",
                detail="The cursor does not contain a valid revision-thread timestamp.",
            )
        return result

    @staticmethod
    def _validate_operations(
        aggregate: AnnotationAggregate, operations: Sequence[AnnotationOperation]
    ) -> None:
        operation_ids = [operation.operation_id for operation in operations]
        if len(operation_ids) != len(set(operation_ids)):
            raise AnnotationMutationConflictError("operation_id is duplicated in the revision")
        existing_ids = {
            operation.operation_id
            for revision in aggregate.revisions
            for operation in revision.operations
        }
        reused = existing_ids.intersection(operation_ids)
        if reused:
            raise AnnotationMutationConflictError(
                "operation_id was already used in this task",
                details={"operation_ids": sorted(reused)},
            )
