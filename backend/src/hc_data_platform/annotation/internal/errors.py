"""Annotation domain exceptions, provider stub, fingerprints, and interval math."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence

from hc_data_platform.core.errors import ProblemException, problem

from ..models import (
    AnnotationOperation,
    AnnotationRevision,
    AnnotationTag,
    AutoAnnotationCapability,
    EpisodeOutcome,
    ExclusionRange,
    OperationKind,
)
from ..validation import (
    stable_hash,
)


class AnnotationError(ProblemException):
    status = 400
    code = "ANNOTATION_ERROR"
    title = "Annotation request failed"

    def __init__(self, detail: str, *, details: dict[str, object] | None = None) -> None:
        super().__init__(
            problem(
                status=self.status,
                code=self.code,
                title=self.title,
                detail=detail,
                details=details,
            ).problem
        )


class AnnotationNotFoundError(AnnotationError):
    status = 404
    code = "ANNOTATION_TASK_NOT_FOUND"
    title = "Annotation task not found"


class AnnotationConflictError(AnnotationError):
    """A stale expected revision or ETag; maps to the required HTTP 409."""

    status = 409
    code = "ANNOTATION_REVISION_CONFLICT"
    title = "Annotation revision conflict"


class AnnotationMutationConflictError(AnnotationConflictError):
    status = 409
    code = "CLIENT_MUTATION_ID_REUSED"
    title = "Client mutation ID reused"


class AnnotationIdempotencyConflictError(AnnotationConflictError):
    status = 409
    code = "IDEMPOTENCY_KEY_REUSED"
    title = "Idempotency key reused"


class AnnotationClaimConflictError(AnnotationConflictError):
    status = 409
    code = "ANNOTATION_TASK_ALREADY_CLAIMED"
    title = "Annotation task already claimed"


class AnnotationPermissionError(AnnotationError):
    status = 403
    code = "ANNOTATION_FORBIDDEN"
    title = "Annotation access denied"


class InvalidAnnotationStateError(AnnotationError):
    status = 409
    code = "ANNOTATION_INVALID_STATE"
    title = "Invalid annotation state"


class AnnotationValidationError(AnnotationError):
    status = 422
    code = "ANNOTATION_TAG_VALIDATION_FAILED"
    title = "Annotation Tag validation failed"


class AnnotationRestoreTargetError(AnnotationError):
    status = 422
    code = "ANNOTATION_RESTORE_TARGET_INVALID"
    title = "Annotation restore target is invalid"


class AnnotationPolicyUnconfirmedError(AnnotationError):
    status = 409
    code = "ANNOTATION_REVIEW_POLICY_UNCONFIRMED"
    title = "Annotation review policy is not confirmed"


class TagSchemaImmutableError(AnnotationError):
    status = 409
    code = "TAG_SCHEMA_VERSION_IMMUTABLE"
    title = "Published Tag Schema version is immutable"


class FeatureDisabledError(AnnotationError):
    status = 503
    code = "AUTO_ANNOTATION_PROVIDER_UNAVAILABLE"
    title = "Automatic annotation provider unavailable"


class DisabledAutoAnnotationProvider:
    """Fail-closed adapter used when no production provider is configured."""

    @property
    def enabled(self) -> bool:
        return False

    def capability(self) -> AutoAnnotationCapability:
        return AutoAnnotationCapability(enabled=False, code="PROVIDER_UNAVAILABLE")

    def request(self, *, task_id: str, revision: int) -> str:
        del task_id, revision
        raise FeatureDisabledError(
            "no automatic annotation provider is configured for this deployment"
        )


def annotation_etag(task_id: str, revision: int, state_version: int) -> str:
    """Strong ETag covering immutable content and mutable workflow pointers."""

    return f'"annotation:{task_id}:{revision}:{state_version}"'


def _fingerprint_save(
    *,
    actor_id: str,
    operations: Sequence[AnnotationOperation],
    tags: Sequence[AnnotationTag],
    episode_outcome: EpisodeOutcome,
    expected_revision: int,
    if_match: str,
) -> str:
    payload = {
        "actor_id": actor_id,
        "expected_revision": expected_revision,
        "if_match": if_match,
        "operations": [operation.model_dump(mode="json") for operation in operations],
        "tags": [tag.model_dump(mode="json") for tag in tags],
    }
    if episode_outcome != EpisodeOutcome.UNMARKED:
        payload["episode_outcome"] = episode_outcome.value
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _fingerprint_submit(
    *,
    actor_id: str,
    task_id: str,
    revision: AnnotationRevision,
    if_match: str,
    submission_kind: str = "ANNOTATION",
    reason: str = "",
) -> str:
    payload: dict[str, object] = {
        "actor_id": actor_id,
        "task_id": task_id,
        "revision": revision.revision,
        "revision_content_hash": revision.content_hash,
        "if_match": if_match,
    }
    if submission_kind != "ANNOTATION" or reason:
        payload["submission_kind"] = submission_kind
        payload["reason"] = reason
    return stable_hash(payload)


def normalize_operations(
    revisions: Sequence[AnnotationRevision], revision: int
) -> tuple[ExclusionRange, ...]:
    """Replay append-only operations into canonical, disjoint half-open ranges."""

    if revision < 0 or revision >= len(revisions):
        raise AnnotationNotFoundError(
            "the requested annotation revision does not exist",
            details={"revision": revision},
        )
    intervals: list[tuple[int, int]] = []
    for saved_revision in revisions[1 : revision + 1]:
        for operation in saved_revision.operations:
            if operation.kind is OperationKind.EXCLUDE:
                intervals = _add_interval(intervals, operation.start_step, operation.end_step)
            else:
                intervals = _subtract_interval(intervals, operation.start_step, operation.end_step)
    return tuple(ExclusionRange(start_step=start, end_step=end) for start, end in intervals)


def _add_interval(
    intervals: Sequence[tuple[int, int]], start: int, end: int
) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for current_start, current_end in sorted((*intervals, (start, end))):
        if not merged or current_start > merged[-1][1]:
            merged.append((current_start, current_end))
        else:
            previous_start, previous_end = merged[-1]
            merged[-1] = (previous_start, max(previous_end, current_end))
    return merged


def _subtract_interval(
    intervals: Sequence[tuple[int, int]], start: int, end: int
) -> list[tuple[int, int]]:
    result: list[tuple[int, int]] = []
    for current_start, current_end in intervals:
        if end <= current_start or start >= current_end:
            result.append((current_start, current_end))
            continue
        if current_start < start:
            result.append((current_start, start))
        if end < current_end:
            result.append((end, current_end))
    return result


def _interval_difference(
    source: Sequence[ExclusionRange],
    subtract: Sequence[ExclusionRange],
) -> tuple[tuple[int, int], ...]:
    """Return the half-open pieces in ``source`` but not in ``subtract``.

    Both inputs are normalized immutable revision facts.  Keeping the transform
    here makes a restore an append-only sequence of explicit EXCLUDE/RESTORE
    operations rather than an unsafe replacement of prior operation history.
    """

    result: list[tuple[int, int]] = []
    for source_range in source:
        pieces = [(source_range.start_step, source_range.end_step)]
        for excluded in subtract:
            next_pieces: list[tuple[int, int]] = []
            for start, end in pieces:
                if excluded.end_step <= start or excluded.start_step >= end:
                    next_pieces.append((start, end))
                    continue
                if start < excluded.start_step:
                    next_pieces.append((start, excluded.start_step))
                if excluded.end_step < end:
                    next_pieces.append((excluded.end_step, end))
            pieces = next_pieces
            if not pieces:
                break
        result.extend(pieces)
    return tuple(result)
