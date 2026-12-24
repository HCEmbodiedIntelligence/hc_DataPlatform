from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hc_data_platform.annotation.internal.errors import (
    AnnotationIdempotencyConflictError,
    InvalidAnnotationStateError,
)
from hc_data_platform.annotation.models import (
    AnnotationActor,
    AnnotationStatus,
    AnnotationTag,
    AnnotationTaskCreationSource,
    ReviewDecision,
    SelfReviewPolicy,
    SubmissionKind,
)
from hc_data_platform.annotation.repository import InMemoryAnnotationRepository
from hc_data_platform.annotation.router import configure_annotation, get_annotation_auth, router
from hc_data_platform.annotation.service import AnnotationService
from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity

ANNOTATOR_CAPS = (
    "annotation_task.read",
    "annotation_task.claim",
    "annotation.edit",
    "annotation_draft.edit",
    "annotation.save",
    "annotation.submit",
)
REVIEWER_CAPS = (
    "annotation_task.read",
    "annotation.review",
)


def _actor(actor_id: str, *caps: str) -> AnnotationActor:
    return AnnotationActor(
        actor_id=actor_id,
        project_ids=("project-a",),
        capabilities=frozenset(caps),
    )


def _data_ref(episode_id: str = "ep-1") -> DataVersionRef:
    return DataVersionRef(
        identity=EpisodeIdentity(
            organization_id="org-1",
            project_id="project-a",
            region_code="cn-beijing",
            dataset_id="dataset-a",
            episode_id=episode_id,
            rollout_id=f"rollout-{episode_id}",
        ),
        data_version_id=f"dv-{episode_id}",
        version=1,
        content_hash="a" * 64,
        schema_snapshot_id="schema-snap-1",
        package_prefix=f"org-1/project-a/dataset-a/{episode_id}/v1/",
        frame_count=100,
    )


def _make_service() -> tuple[AnnotationService, InMemoryAnnotationRepository]:
    repo = InMemoryAnnotationRepository()
    service = AnnotationService(repo, self_review_policy=SelfReviewPolicy.DENY)
    return service, repo


def test_delete_submission_bypasses_tag_validation_and_supports_idempotency() -> None:
    service, repo = _make_service()
    ref = _data_ref()
    service.create_task(
        task_id="task-del-1",
        project_id="project-a",
        region_code="cn-beijing",
        dataset_id="dataset-a",
        dataset_version=1,
        rollout_id=ref.identity.rollout_id,
        creation_source=AnnotationTaskCreationSource.SYSTEM_EPISODE,
        base_lance_version=None,
        base_step_count=100,
        data_ref=ref,
    )
    annotator = _actor("ann-1", *ANNOTATOR_CAPS)
    claimed = service.claim("task-del-1", annotator)

    # Save an out-of-range/invalid manual tag scenario: save works only if valid,
    # so verify empty tags + DELETE_DATA submission succeeds cleanly with reason.
    submission = service.submit_for_review(
        "task-del-1",
        annotator,
        expected_revision=0,
        if_match=claimed.etag,
        idempotency_key="idem-del-1",
        submission_kind=SubmissionKind.DELETE_DATA,
        reason="  镜头严重遮挡  ",
    )
    assert submission.submission_kind is SubmissionKind.DELETE_DATA
    assert submission.submission_reason == "镜头严重遮挡"

    # Idempotent replay returns exact same submission
    replay = service.submit_for_review(
        "task-del-1",
        annotator,
        expected_revision=0,
        if_match=claimed.etag,
        idempotency_key="idem-del-1",
        submission_kind=SubmissionKind.DELETE_DATA,
        reason="镜头严重遮挡",
    )
    assert replay.submission_id == submission.submission_id

    # Reusing same idempotency key with a different reason fails
    with pytest.raises(AnnotationIdempotencyConflictError):
        service.submit_for_review(
            "task-del-1",
            annotator,
            expected_revision=0,
            if_match=claimed.etag,
            idempotency_key="idem-del-1",
            submission_kind=SubmissionKind.DELETE_DATA,
            reason="其他原因",
        )

    task = service.read_task("task-del-1", annotator)
    assert task.status is AnnotationStatus.SUBMITTED
    assert task.current_submission_kind is SubmissionKind.DELETE_DATA
    assert repo.get_task("task-del-1") is not None


def test_delete_submission_requires_bound_episode_data_ref() -> None:
    service, _ = _make_service()
    service.create_task(
        task_id="task-legacy-1",
        project_id="project-a",
        dataset_id="dataset-a",
        dataset_version=1,
        rollout_id="rollout-legacy-1",
    )
    annotator = _actor("ann-1", *ANNOTATOR_CAPS)
    claimed = service.claim("task-legacy-1", annotator)

    with pytest.raises(InvalidAnnotationStateError):
        service.submit_for_review(
            "task-legacy-1",
            annotator,
            expected_revision=0,
            if_match=claimed.etag,
            idempotency_key="idem-legacy-del",
            submission_kind=SubmissionKind.DELETE_DATA,
            reason="bad",
        )


def test_return_delete_submission_keeps_episode_and_allows_normal_annotation() -> None:
    service, repo = _make_service()
    ref = _data_ref("ep-keep")
    service.create_task(
        task_id="task-keep-1",
        project_id="project-a",
        region_code="cn-beijing",
        dataset_id="dataset-a",
        dataset_version=1,
        rollout_id=ref.identity.rollout_id,
        creation_source=AnnotationTaskCreationSource.SYSTEM_EPISODE,
        base_lance_version=None,
        base_step_count=100,
        data_ref=ref,
    )
    annotator = _actor("ann-1", *ANNOTATOR_CAPS)
    reviewer = _actor("rev-1", *REVIEWER_CAPS)
    claimed = service.claim("task-keep-1", annotator)
    sub = service.submit_for_review(
        "task-keep-1",
        annotator,
        expected_revision=0,
        if_match=claimed.etag,
        idempotency_key="idem-keep-del",
        submission_kind=SubmissionKind.DELETE_DATA,
        reason="疑似无效",
    )
    submitted_task = service.read_task("task-keep-1", reviewer)

    result = service.review(
        "task-keep-1",
        reviewer,
        ReviewDecision.NEEDS_REVISION,
        revision=sub.revision,
        submission_id=sub.submission_id,
        if_match=submitted_task.etag,
        comment="数据正常，请继续标注",
    )
    assert result is None

    after_return = service.read_task("task-keep-1", annotator)
    assert after_return.status is AnnotationStatus.NEEDS_REVISION
    listed = repo.list_task_rows("project-a")
    assert [t.task_id for t in listed] == ["task-keep-1"]

    # Annotator can now save a normal tag and submit normal annotation
    saved = service.save_draft(
        "task-keep-1",
        annotator,
        (),
        tags=(
            AnnotationTag(
                annotation_id="tag-1",
                tag_id="custom:pick",
                label="抓取",
                path=("custom:pick",),
                start_step=0,
                end_step=50,
            ),
        ),
        expected_revision=0,
        if_match=after_return.etag,
        client_mutation_id="save-after-return",
    )
    after_save = service.read_task("task-keep-1", annotator)
    normal_sub = service.submit_for_review(
        "task-keep-1",
        annotator,
        expected_revision=saved.revision,
        if_match=after_save.etag,
        idempotency_key="idem-normal-sub",
    )
    assert normal_sub.submission_kind is SubmissionKind.ANNOTATION
    assert service.read_task("task-keep-1", annotator).current_submission_kind is SubmissionKind.ANNOTATION


def test_approve_delete_submission_sets_rejected_and_hides_from_queue() -> None:
    service, repo = _make_service()
    ref = _data_ref("ep-drop")
    service.create_task(
        task_id="task-drop-1",
        project_id="project-a",
        region_code="cn-beijing",
        dataset_id="dataset-a",
        dataset_version=1,
        rollout_id=ref.identity.rollout_id,
        creation_source=AnnotationTaskCreationSource.SYSTEM_EPISODE,
        base_lance_version=None,
        base_step_count=100,
        data_ref=ref,
    )
    annotator = _actor("ann-1", *ANNOTATOR_CAPS)
    reviewer = _actor("rev-1", *REVIEWER_CAPS)
    claimed = service.claim("task-drop-1", annotator)
    sub = service.submit_for_review(
        "task-drop-1",
        annotator,
        expected_revision=0,
        if_match=claimed.etag,
        idempotency_key="idem-drop-del",
        submission_kind=SubmissionKind.DELETE_DATA,
        reason="画面损坏",
    )
    submitted_task = service.read_task("task-drop-1", reviewer)

    result = service.review(
        "task-drop-1",
        reviewer,
        ReviewDecision.APPROVE,
        revision=sub.revision,
        submission_id=sub.submission_id,
        if_match=submitted_task.etag,
        comment="确认删除",
    )
    assert result is None

    after_approve = service.read_task("task-drop-1", reviewer)
    assert after_approve.status is AnnotationStatus.REJECTED
    assert after_approve.approved_revision is None
    assert after_approve.approved_review_id is None
    assert repo.list_task_rows("project-a") == ()
    assert repo.list_for_project("project-a") == ()

    history = service.get_history("task-drop-1", reviewer)
    assert history.reviews[-1].decision is ReviewDecision.APPROVE
    assert history.reviews[-1].comment == "确认删除"


def test_router_delete_review_endpoints() -> None:
    service, repo = _make_service()
    ref = _data_ref("ep-http")
    service.create_task(
        task_id="task-http-1",
        project_id="project-a",
        region_code="cn-beijing",
        dataset_id="dataset-a",
        dataset_version=1,
        rollout_id=ref.identity.rollout_id,
        creation_source=AnnotationTaskCreationSource.SYSTEM_EPISODE,
        base_lance_version=None,
        base_step_count=100,
        data_ref=ref,
    )
    annotator = _actor("ann-1", *ANNOTATOR_CAPS)
    reviewer = _actor("rev-1", *REVIEWER_CAPS)
    current_actor = {"actor": annotator}

    app = FastAPI()
    app.include_router(router)
    configure_annotation(service)
    app.dependency_overrides[get_annotation_auth] = lambda: current_actor["actor"]
    client = TestClient(app)

    claimed = service.claim("task-http-1", annotator)
    res = client.post(
        "/api/v1/annotation-tasks/task-http-1/submit",
        headers={"If-Match": claimed.etag, "Idempotency-Key": str(uuid4())},
        json={
            "expected_revision": 0,
            "submission_kind": "DELETE_DATA",
            "reason": "非目标场景",
        },
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["submission_kind"] == "DELETE_DATA"
    assert body["submission_reason"] == "非目标场景"
    submit_etag = res.headers["ETag"]

    current_actor["actor"] = reviewer
    rev_res = client.post(
        "/api/v1/annotation-tasks/task-http-1/reviews",
        headers={"If-Match": submit_etag},
        json={
            "revision": 0,
            "submission_id": body["submission_id"],
            "decision": "APPROVE",
            "comment": "同意删除",
        },
    )
    assert rev_res.status_code == 200, rev_res.text
    assert rev_res.json()["status"] == "REJECTED"
    assert repo.list_task_rows("project-a") == ()


class _FakeCursor:
    def __init__(self, *, version_exists: bool, processed_row: object = ("rec-42", "task-pg-1")) -> None:
        self.version_exists = version_exists
        self.processed_row = processed_row
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self._last_sql = ""

    def execute(self, query: str, params: object = ()) -> None:
        normalized = " ".join(query.split())
        self._last_sql = normalized
        self.calls.append((normalized, tuple(params)))  # type: ignore[arg-type]

    def fetchone(self) -> object | None:
        if "FROM episode_store.versions" in self._last_sql:
            return (1,) if self.version_exists else None
        if "FROM ingest.recording_episode_processing" in self._last_sql:
            return self.processed_row
        return None


def test_postgres_retire_deleted_episode_executes_retirement_sql() -> None:
    from hc_data_platform.annotation.internal.errors import AnnotationConflictError
    from hc_data_platform.annotation.internal.postgres_tasks import _PostgresAnnotationTasksMixin
    from hc_data_platform.annotation.models import AnnotationReview, AnnotationTask

    ref = _data_ref("ep-pg")
    task = AnnotationTask(
        task_id="task-pg-1",
        project_id="project-a",
        region_code="cn-beijing",
        dataset_id="dataset-a",
        dataset_version=1,
        rollout_id=ref.identity.rollout_id,
        creation_source=AnnotationTaskCreationSource.SYSTEM_EPISODE,
        base_lance_version=None,
        base_step_count=100,
        data_ref=ref,
        current_revision=0,
        state_version=2,
        status=AnnotationStatus.REJECTED,
        etag='"v2"',
    )
    review = AnnotationReview(
        review_id="rev-pg-1",
        submission_id="sub-pg-1",
        task_id="task-pg-1",
        revision=0,
        reviewer_id="reviewer-1",
        data_ref=ref,
        decision=ReviewDecision.APPROVE,
        comment="confirmed delete",
    )

    cursor = _FakeCursor(version_exists=True, processed_row=("rec-42", "task-pg-1"))
    _PostgresAnnotationTasksMixin._retire_deleted_episode(cursor, task=task, review=review)

    sqls = [sql for sql, _ in cursor.calls]
    assert len(sqls) == 4
    assert "SELECT 1 FROM episode_store.versions" in sqls[0]
    assert "FOR UPDATE" in sqls[0]
    assert "SELECT recording_id, annotation_task_id FROM ingest.recording_episode_processing" in sqls[1]
    assert "UPDATE ingest.raw_source_episodes SET status = 'DISCARDED'" in sqls[2]
    assert "INSERT INTO episode_store.qc_retired_versions" in sqls[3]
    insert_params = cursor.calls[3][1]
    assert insert_params == (
        "org-1",
        "project-a",
        "cn-beijing",
        "dataset-a",
        "ep-pg",
        "dv-ep-pg",
        "rec-42",
        "task-pg-1",
        "annotation-review:rev-pg-1",
    )

    missing_cursor = _FakeCursor(version_exists=False)
    with pytest.raises(AnnotationConflictError):
        _PostgresAnnotationTasksMixin._retire_deleted_episode(
            missing_cursor, task=task, review=review
        )
    assert len(missing_cursor.calls) == 1

