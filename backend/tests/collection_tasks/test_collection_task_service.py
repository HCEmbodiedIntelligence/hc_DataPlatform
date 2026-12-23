from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest

from hc_data_platform.collection_tasks.models import (
    CollectionTarget,
    CollectionTaskAttainmentStatus,
    CollectionTaskStatus,
    CollectionTaskTargetMetricStatus,
    CreateCollectionTask,
    QcOutcome,
    UpdateCollectionTask,
)
from hc_data_platform.collection_tasks.repository import InMemoryCollectionTaskRepository
from hc_data_platform.collection_tasks.service import CollectionTaskService
from hc_data_platform.core.errors import ProblemException

ORGANIZATION_ID = "org-a"


def command(*, name: str = "Bin picking") -> CreateCollectionTask:
    return CreateCollectionTask(
        name=name,
        type="COLLECTION",
        scenario="transparent-parts",
        description="Collect representative packages.",
        target=CollectionTarget(package_count=10),
    )


def create_task(
    service: CollectionTaskService,
    *,
    key: str = "create-1",
) -> tuple[str, str]:
    result = service.create(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        command=command(),
        idempotency_key=key,
    )
    return result.record.collection_task_id, service.etag(result.record)


def assert_problem(captured: pytest.ExceptionInfo[ProblemException], code: str) -> None:
    assert captured.value.problem.code == code


def race_close(
    barrier: Barrier,
    service: CollectionTaskService,
    task_id: str,
    etag: str,
    iteration: int,
) -> str:
    barrier.wait()
    return service.close(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=task_id,
        if_match=etag,
        idempotency_key=f"close-{iteration}",
    ).record.status.value


def race_associate(
    barrier: Barrier,
    repository: InMemoryCollectionTaskRepository,
    task_id: str,
    iteration: int,
) -> str:
    barrier.wait()
    try:
        repository.record_received_package(
            organization_id=ORGANIZATION_ID,
            project_id="project-a",
            collection_task_id=task_id,
            package_id=f"package-{iteration}",
        )
        return "associated"
    except ProblemException as exc:
        assert exc.problem.code == "COLLECTION_TASK_CLOSED"
        return "closed"


def test_create_is_idempotent_and_exploratory_tasks_remain_explicitly_untargeted() -> None:
    service = CollectionTaskService()
    without_policy = CreateCollectionTask(
        name="Open policy",
        type="COLLECTION",
        scenario="general",
    )

    first = service.create(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        command=without_policy,
        idempotency_key="same-key",
    )
    replay = service.create(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        command=without_policy,
        idempotency_key="same-key",
    )

    assert replay.replayed is True
    assert first.record == replay.record
    assert first.record.status is CollectionTaskStatus.ACTIVE
    assert first.record.target is None
    assert first.record.quality_threshold is None
    assert first.record.task_code == "00000001"
    with pytest.raises(ValueError):
        CollectionTarget()
    with pytest.raises(ValueError):
        CollectionTarget(package_count=0)
    with pytest.raises(ValueError):
        CollectionTarget(duration_seconds=-1)

    with pytest.raises(ProblemException) as reused:
        service.create(
            organization_id=ORGANIZATION_ID,
            project_id="project-a",
            command=command(name="Different request"),
            idempotency_key="same-key",
        )
    assert_problem(reused, "IDEMPOTENCY_KEY_REUSED")


def test_tasks_can_share_an_existing_dataset_and_reassignment_locks_after_upload() -> None:
    first_dataset = "dataset_shared_collection"
    second_dataset = "dataset_other_collection"
    repository = InMemoryCollectionTaskRepository(
        assignable_datasets=(
            (ORGANIZATION_ID, "project-a", first_dataset),
            (ORGANIZATION_ID, "project-a", second_dataset),
        )
    )
    service = CollectionTaskService(repository)

    first = service.create(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        command=command().model_copy(update={"dataset_id": first_dataset}),
        idempotency_key="shared-dataset-first",
    ).record
    second = service.create(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        command=command(name="Second task").model_copy(update={"dataset_id": first_dataset}),
        idempotency_key="shared-dataset-second",
    ).record

    assert first.dataset_id == second.dataset_id == first_dataset
    reassigned = service.update(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=second.collection_task_id,
        command=UpdateCollectionTask(dataset_id=second_dataset),
        if_match=service.etag(second),
    )
    assert reassigned.dataset_id == second_dataset

    repository.record_received_package(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=second.collection_task_id,
        package_id="received-package",
    )
    with pytest.raises(ProblemException) as locked:
        service.update(
            organization_id=ORGANIZATION_ID,
            project_id="project-a",
            collection_task_id=second.collection_task_id,
            command=UpdateCollectionTask(dataset_id=first_dataset),
            if_match=service.etag(reassigned),
        )
    assert_problem(locked, "COLLECTION_TASK_DATASET_REASSIGNMENT_BLOCKED")


def test_dataset_assignment_rejects_unknown_scope_and_explicit_null() -> None:
    service = CollectionTaskService()
    with pytest.raises(ProblemException) as unavailable:
        service.create(
            organization_id=ORGANIZATION_ID,
            project_id="project-a",
            command=command().model_copy(update={"dataset_id": "dataset_unknown_scope"}),
            idempotency_key="unknown-dataset",
        )
    assert_problem(unavailable, "COLLECTION_TASK_DATASET_NOT_ASSIGNABLE")

    with pytest.raises(ValueError):
        CreateCollectionTask.model_validate(
            {
                "dataset_id": None,
                "name": "Invalid null",
                "type": "COLLECTION",
                "scenario": "general",
            }
        )
    with pytest.raises(ValueError):
        UpdateCollectionTask.model_validate({"dataset_id": None})


@pytest.mark.parametrize(
    ("initial_status", "action", "allowed", "final_status"),
    [
        (CollectionTaskStatus.ACTIVE, "update", True, CollectionTaskStatus.ACTIVE),
        (CollectionTaskStatus.ACTIVE, "close", True, CollectionTaskStatus.CLOSED),
        (CollectionTaskStatus.ACTIVE, "cancel", True, CollectionTaskStatus.CANCELLED),
        (CollectionTaskStatus.CLOSED, "update", False, CollectionTaskStatus.CLOSED),
        (CollectionTaskStatus.CLOSED, "close", True, CollectionTaskStatus.CLOSED),
    ],
)
def test_state_table(
    initial_status: CollectionTaskStatus,
    action: str,
    allowed: bool,
    final_status: CollectionTaskStatus,
) -> None:
    service = CollectionTaskService()
    task_id, active_etag = create_task(service)
    current_etag = active_etag
    if initial_status is CollectionTaskStatus.CLOSED:
        closed = service.close(
            organization_id=ORGANIZATION_ID,
            project_id="project-a",
            collection_task_id=task_id,
            if_match=active_etag,
            idempotency_key="initial-close",
        )
        current_etag = service.etag(closed.record)

    if action == "update":

        def invoke() -> Any:
            return service.update(
                organization_id=ORGANIZATION_ID,
                project_id="project-a",
                collection_task_id=task_id,
                command=UpdateCollectionTask(description="updated"),
                if_match=current_etag,
            )

    elif action == "close":

        def invoke() -> Any:
            return service.close(
                organization_id=ORGANIZATION_ID,
                project_id="project-a",
                collection_task_id=task_id,
                if_match=current_etag,
                idempotency_key="table-close",
            ).record

    else:

        def invoke() -> Any:
            return service.cancel(
                organization_id=ORGANIZATION_ID,
                project_id="project-a",
                collection_task_id=task_id,
                if_match=current_etag,
                idempotency_key="table-cancel",
            ).record

    if allowed:
        record = invoke()
        assert record.status is final_status
    else:
        with pytest.raises(ProblemException) as rejected:
            invoke()
        assert_problem(rejected, "COLLECTION_TASK_CLOSED")
        assert service.detail(ORGANIZATION_ID, "project-a", task_id).status is final_status


def test_update_requires_current_etag_and_only_changes_confirmed_fields() -> None:
    service = CollectionTaskService()
    task_id, etag = create_task(service)
    updated = service.update(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=task_id,
        command=UpdateCollectionTask(
            name="Updated name",
            target=CollectionTarget(duration_seconds=12.5),
            quality_threshold=0.92,
        ),
        if_match=etag,
    )
    assert updated.name == "Updated name"
    assert updated.target == CollectionTarget(duration_seconds=12.5)
    assert updated.quality_threshold == 0.92

    with pytest.raises(ProblemException) as stale:
        service.update(
            organization_id=ORGANIZATION_ID,
            project_id="project-a",
            collection_task_id=task_id,
            command=UpdateCollectionTask(description="stale"),
            if_match=etag,
        )
    assert_problem(stale, "ETAG_MISMATCH")

    with pytest.raises(ValueError):
        UpdateCollectionTask(name=None)


def test_close_cancel_and_reopen_are_explicit_idempotent_transitions() -> None:
    service = CollectionTaskService()
    task_id, etag = create_task(service)

    first = service.close(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=task_id,
        if_match=etag,
        idempotency_key="close-1",
    )
    replay = service.close(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=task_id,
        if_match=etag,
        idempotency_key="close-1",
    )

    assert first.record == replay.record
    assert replay.replayed is True
    assert first.record.status is CollectionTaskStatus.CLOSED
    reopened = service.reopen(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=task_id,
        if_match=service.etag(first.record),
        idempotency_key="reopen-1",
    )
    assert reopened.record.status is CollectionTaskStatus.ACTIVE
    assert (
        service.reopen(
            organization_id=ORGANIZATION_ID,
            project_id="project-a",
            collection_task_id=task_id,
            if_match=service.etag(first.record),
            idempotency_key="reopen-1",
        ).replayed
        is True
    )

    cancelled = service.cancel(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=task_id,
        if_match=service.etag(reopened.record),
        idempotency_key="cancel-1",
    )
    assert cancelled.record.status is CollectionTaskStatus.CANCELLED
    with pytest.raises(ProblemException) as cannot_edit_cancelled:
        service.update(
            organization_id=ORGANIZATION_ID,
            project_id="project-a",
            collection_task_id=task_id,
            command=UpdateCollectionTask(description="must reopen first"),
            if_match=service.etag(cancelled.record),
        )
    assert_problem(cannot_edit_cancelled, "COLLECTION_TASK_CANCELLED")


def test_progress_reports_target_attainment_without_automatic_state_change() -> None:
    repository = InMemoryCollectionTaskRepository()
    service = CollectionTaskService(repository)
    created = service.create(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        command=CreateCollectionTask(
            name="Attainment",
            type="COLLECTION",
            scenario="integration",
            target=CollectionTarget(package_count=2, duration_seconds=20),
            quality_threshold=0.75,
        ),
        idempotency_key="attainment-create",
    ).record

    repository.record_received_package(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=created.collection_task_id,
        package_id="package-1",
        qc_outcome=QcOutcome.PASS,
        admitted=True,
        duration_seconds=10,
    )
    partial = service.progress(
        ORGANIZATION_ID,
        "project-a",
        created.collection_task_id,
        "cn-test",
    )
    assert partial.attainment.status is CollectionTaskAttainmentStatus.IN_PROGRESS
    assert partial.attainment.package_count is not None
    assert partial.attainment.package_count.progress == 0.5
    assert partial.attainment.duration_seconds is not None
    assert partial.attainment.duration_seconds.progress == 0.5

    repository.record_received_package(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=created.collection_task_id,
        package_id="package-2",
        duration_seconds=10,
    )
    pending_qc = service.progress(
        ORGANIZATION_ID,
        "project-a",
        created.collection_task_id,
        "cn-test",
    )
    assert pending_qc.attainment.status is CollectionTaskAttainmentStatus.IN_PROGRESS
    assert pending_qc.attainment.quality_status.value == "PENDING_QC"
    assert pending_qc.captured_duration_seconds == 10

    repository.record_received_package(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=created.collection_task_id,
        package_id="package-2",
        qc_outcome=QcOutcome.PASS,
        admitted=True,
    )
    attained = service.progress(
        ORGANIZATION_ID,
        "project-a",
        created.collection_task_id,
        "cn-test",
    )
    assert attained.attainment.status is CollectionTaskAttainmentStatus.ATTAINED
    assert attained.status is CollectionTaskStatus.ACTIVE

    repository.record_received_package(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=created.collection_task_id,
        package_id="package-3",
        qc_outcome=QcOutcome.PASS,
        duration_seconds=5,
        admitted=True,
    )
    exceeded = service.progress(
        ORGANIZATION_ID,
        "project-a",
        created.collection_task_id,
        "cn-test",
    )
    assert exceeded.attainment.status is CollectionTaskAttainmentStatus.EXCEEDED
    assert exceeded.attainment.package_count is not None
    assert exceeded.attainment.package_count.status is CollectionTaskTargetMetricStatus.EXCEEDED


def test_duration_target_stays_unknown_when_an_admitted_episode_lacks_duration() -> None:
    repository = InMemoryCollectionTaskRepository()
    service = CollectionTaskService(repository)
    task_id = service.create(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        command=CreateCollectionTask(
            name="Duration evidence",
            type="COLLECTION",
            scenario="integration",
            target=CollectionTarget(duration_seconds=60),
        ),
        idempotency_key="duration-create",
    ).record.collection_task_id
    repository.record_received_package(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=task_id,
        package_id="legacy-manifest-without-time-range",
        admitted=True,
    )

    progress = service.progress(ORGANIZATION_ID, "project-a", task_id, "cn-test")
    assert progress.captured_duration_seconds is None
    assert progress.duration_unknown_package_count == 1
    assert progress.attainment.duration_seconds is not None
    assert progress.attainment.duration_seconds.status is CollectionTaskTargetMetricStatus.UNKNOWN
    assert progress.attainment.status is CollectionTaskAttainmentStatus.IN_PROGRESS


def test_progress_counts_distinct_received_packages_and_latest_qc_facts() -> None:
    repository = InMemoryCollectionTaskRepository()
    service = CollectionTaskService(repository)
    task_id, _ = create_task(service)

    facts = {
        "package-1": QcOutcome.PASS,
        "package-2": QcOutcome.PASS,
        "package-3": QcOutcome.RISK,
        "package-4": QcOutcome.REJECT,
        "package-5": None,
    }
    for index, (package_id, outcome) in enumerate(facts.items()):
        repository.record_received_package(
            organization_id=ORGANIZATION_ID,
            project_id="project-a",
            collection_task_id=task_id,
            package_id=package_id,
            qc_outcome=outcome,
            device_ids=("device-a", f"device-{index}"),
            camera_ids=("camera-front",),
            topic_names=("/camera/front",),
        )
    # A latest-result update changes the outcome but never duplicates the package.
    repository.record_received_package(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=task_id,
        package_id="package-3",
        qc_outcome=QcOutcome.PASS,
    )

    progress = service.progress(ORGANIZATION_ID, "project-a", task_id, "cn-test")
    assert progress.received_package_count == 5
    assert progress.qc.evaluated_count == 4
    assert progress.qc.pass_count == 3
    assert progress.qc.risk_count == 0
    assert progress.qc.reject_count == 1
    assert progress.qc.pending_count == 1
    assert progress.qc.pass_rate.numerator == 3
    assert progress.qc.pass_rate.denominator == 4
    assert progress.qc.pass_rate.value == 0.75
    assert progress.observed_sources.device_ids == (
        "device-0",
        "device-1",
        "device-2",
        "device-3",
        "device-4",
        "device-a",
    )
    assert progress.observed_sources.camera_ids == ("camera-front",)
    assert progress.observed_sources.topic_names == ("/camera/front",)


def test_progress_rate_is_unknown_without_an_evaluated_denominator() -> None:
    repository = InMemoryCollectionTaskRepository()
    service = CollectionTaskService(repository)
    task_id, _ = create_task(service)
    repository.record_received_package(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=task_id,
        package_id="pending",
    )

    progress = service.progress(ORGANIZATION_ID, "project-a", task_id, "cn-test")
    assert progress.qc.pass_rate.numerator == 0
    assert progress.qc.pass_rate.denominator == 0
    assert progress.qc.pass_rate.value is None
    assert progress.qc.pending_count == 1


def test_packages_lists_every_received_package_with_its_current_gate() -> None:
    repository = InMemoryCollectionTaskRepository()
    service = CollectionTaskService(repository)
    task_id, _ = create_task(service)
    for package_id, outcome in (
        ("pending", None),
        ("passing", QcOutcome.PASS),
        ("risky", QcOutcome.RISK),
        ("rejected", QcOutcome.REJECT),
    ):
        repository.record_received_package(
            organization_id=ORGANIZATION_ID,
            project_id="project-a",
            collection_task_id=task_id,
            package_id=package_id,
            qc_outcome=outcome,
        )

    packages = service.packages(ORGANIZATION_ID, "project-a", task_id, "cn-test")
    assert len(packages.items) == 4
    assert {item.data_package_id: item.state.value for item in packages.items} == {
        "passing": "PROCESSING",
        "pending": "PENDING_QC",
        "rejected": "QUALITY_REJECTED",
        "risky": "QUALITY_RISK",
    }
    assert all(item.visualizable is False for item in packages.items)


def test_close_and_new_package_association_are_linearized() -> None:
    for iteration in range(100):
        repository = InMemoryCollectionTaskRepository()
        service = CollectionTaskService(repository)
        task_id, etag = create_task(service, key=f"create-{iteration}")
        barrier = Barrier(2)

        with ThreadPoolExecutor(max_workers=2) as pool:
            close_result = pool.submit(race_close, barrier, service, task_id, etag, iteration)
            association_result = pool.submit(
                race_associate,
                barrier,
                repository,
                task_id,
                iteration,
            )
            assert close_result.result() == "CLOSED"
            assert association_result.result() in {"associated", "closed"}

        assert (
            service.detail(ORGANIZATION_ID, "project-a", task_id).status
            is CollectionTaskStatus.CLOSED
        )
        received = service.progress(
            ORGANIZATION_ID, "project-a", task_id, "cn-test"
        ).received_package_count
        assert received == (1 if association_result.result() == "associated" else 0)
        with pytest.raises(ProblemException) as after_close:
            repository.record_received_package(
                organization_id=ORGANIZATION_ID,
                project_id="project-a",
                collection_task_id=task_id,
                package_id=f"later-{iteration}",
            )
        assert_problem(after_close, "COLLECTION_TASK_CLOSED")


def test_cursor_is_bound_to_project_and_filter() -> None:
    service = CollectionTaskService()
    for index in range(3):
        service.create(
            organization_id=ORGANIZATION_ID,
            project_id="project-a",
            command=command(name=f"Task {index}"),
            idempotency_key=f"task-{index}",
        )
    first = service.list(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        status=None,
        limit=2,
        cursor=None,
    )
    assert len(first.items) == 2
    assert first.next_cursor is not None

    second = service.list(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        status=None,
        limit=2,
        cursor=first.next_cursor,
    )
    assert len(second.items) == 1

    with pytest.raises(ProblemException) as cross_scope:
        service.list(
            organization_id="org-b",
            project_id="project-b",
            status=None,
            limit=2,
            cursor=first.next_cursor,
        )
    assert_problem(cross_scope, "INVALID_CURSOR")


def test_cursor_binds_q_and_notes_filters() -> None:
    service = CollectionTaskService()
    for index in range(3):
        service.create(
            organization_id=ORGANIZATION_ID,
            project_id="project-a",
            command=CreateCollectionTask(
                name=f"Alpha Task {index}",
                type="COLLECTION",
                scenario="transparent-parts",
                description="Glass note",
            ),
            idempotency_key=f"filter-cursor-{index}",
        )
    first = service.list(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        status=None,
        q="alpha",
        notes="glass",
        limit=2,
        cursor=None,
    )
    assert len(first.items) == 2
    assert first.next_cursor is not None

    second = service.list(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        status=None,
        q="alpha",
        notes="glass",
        limit=2,
        cursor=first.next_cursor,
    )
    assert len(second.items) == 1

    with pytest.raises(ProblemException) as mismatch:
        service.list(
            organization_id=ORGANIZATION_ID,
            project_id="project-a",
            status=None,
            q="beta",
            notes="glass",
            limit=2,
            cursor=first.next_cursor,
        )
    assert_problem(mismatch, "INVALID_CURSOR")


def test_postgres_batch_progress_uses_one_connection_and_one_capture_scan(monkeypatch) -> None:
    from datetime import datetime, timezone

    from hc_data_platform.collection_tasks import captures as captures_mod
    from hc_data_platform.collection_tasks.models import CollectionTaskStatus
    from hc_data_platform.collection_tasks.postgres import PostgresCollectionTaskRepository

    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    connection_count = 0
    read_captures_calls: list[tuple[str | None, list[str] | None]] = []

    task_rows = [
        (
            "ct-1",
            "org-a",
            "project-a",
            "user-1",
            "dataset_task_1",
            "00000001",
            "Task One",
            "COLLECTION",
            "kitchen",
            "",
            {"package_count": 5},
            None,
            CollectionTaskStatus.ACTIVE.value,
            1,
            "a" * 64,
            now,
            now,
            "",
            {},
        ),
        (
            "ct-2",
            "org-a",
            "project-a",
            "user-1",
            "dataset_task_2",
            "00000002",
            "Task Two",
            "COLLECTION",
            "office",
            "",
            None,
            None,
            CollectionTaskStatus.ACTIVE.value,
            1,
            "b" * 64,
            now,
            now,
            "",
            {},
        ),
    ]
    version_rows = [("dataset_task_1", "ver-1")]
    agg_rows = [
        ("ct-1", now, 2, 2, 0, 0, 12.5, 2, 0, ["rob-1"], ["cam-1"], ["/t1"]),
        ("ct-2", now, 0, 0, 0, 0, None, 0, 0, [], [], []),
    ]

    class FakeCursor:
        def __init__(self):
            self._results = [task_rows, version_rows, agg_rows]
            self._idx = 0
            self.queries: list[str] = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def execute(self, sql, params=()):
            self.queries.append(sql)

        def fetchall(self):
            rows = self._results[self._idx]
            self._idx += 1
            return rows

    cursor = FakeCursor()

    class FakeConnection:
        def cursor(self):
            return cursor

        def close(self):
            pass

    def connect():
        nonlocal connection_count
        connection_count += 1
        return FakeConnection()

    def fake_read_captures(cur, org, proj, reg, task_id=None, *, task_ids=None):
        read_captures_calls.append((task_id, list(task_ids) if task_ids is not None else None))
        return (
            captures_mod.CaptureProgress(
                upload_id="up-1",
                capture_mode="CONTINUOUS",
                rollout_id="ro-1",
                data_package_id="dp-1",
                collection_task_id="ct-1",
                robot_id="rob-cap",
                dataset_id="dataset_task_1",
                upload_state="UPLOADING",
                stage="PROCESSING",
                received=False,
                episode_count=1,
                ready_episode_count=0,
                failed_episode_count=0,
                created_at=now,
            ),
        )

    monkeypatch.setattr(captures_mod, "read_captures", fake_read_captures)

    repo = PostgresCollectionTaskRepository(connect)
    result = repo.batch_progress("org-a", "project-a", ("ct-1", "ct-2"), "cn-hz")
    assert connection_count == 1
    assert read_captures_calls == [(None, ["ct-1", "ct-2"])]
    assert set(result) == {"ct-1", "ct-2"}
    assert result["ct-1"][1].received_package_count == 2
    assert result["ct-1"][1].captures.processing_count == 1
    assert result["ct-2"][1].captures.processing_count == 0


def test_postgres_single_progress_delegates_with_task_filter(monkeypatch) -> None:
    from datetime import datetime, timezone

    from hc_data_platform.collection_tasks import captures as captures_mod
    from hc_data_platform.collection_tasks.models import CollectionTaskStatus
    from hc_data_platform.collection_tasks.postgres import PostgresCollectionTaskRepository
    from hc_data_platform.core.errors import ProblemException

    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    read_captures_calls: list[tuple[str | None, list[str] | None]] = []

    class FakeCursor:
        def __init__(self, results):
            self._results = results
            self._idx = 0

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def execute(self, sql, params=()):
            pass

        def fetchall(self):
            rows = self._results[self._idx]
            self._idx += 1
            return rows

    class FakeConnection:
        def __init__(self, results):
            self._results = results

        def cursor(self):
            return FakeCursor(self._results)

        def close(self):
            pass

    monkeypatch.setattr(
        captures_mod,
        "read_captures",
        lambda cur, org, proj, reg, task_id=None, *, task_ids=None: (
            read_captures_calls.append(task_id) or ()
        ),
    )

    single_repo = PostgresCollectionTaskRepository(
        lambda: FakeConnection(
            [
                [
                    (
                        "ct-1",
                        "org-a",
                        "project-a",
                        "user-1",
                        "dataset_task_1",
                        "00000001",
                        "Task One",
                        "COLLECTION",
                        "kitchen",
                        "",
                        None,
                        None,
                        CollectionTaskStatus.ACTIVE.value,
                        1,
                        "a" * 64,
                        now,
                        now,
                        "",
                        {},
                    )
                ],
                [],
                [("ct-1", now, 1, 1, 0, 0, 5.0, 1, 0, ["rob-1"], [], [])],
            ]
        )
    )
    facts = single_repo.progress("org-a", "project-a", "ct-1", "cn-hz")
    assert read_captures_calls == ["ct-1"]
    assert facts.received_package_count == 1

    missing_repo = PostgresCollectionTaskRepository(lambda: FakeConnection([[]]))
    with pytest.raises(ProblemException) as exc_info:
        missing_repo.progress("org-a", "project-a", "ct-missing", "cn-hz")
    assert exc_info.value.problem.code == "COLLECTION_TASK_NOT_FOUND"


def test_read_captures_passes_task_ids_array() -> None:
    from hc_data_platform.collection_tasks.captures import read_captures

    executed: list[tuple[str, tuple[object, ...]]] = []

    class FakeCursor:
        def execute(self, sql, params=()):
            executed.append((sql, tuple(params)))

        def fetchall(self):
            return []

    assert read_captures(FakeCursor(), "org-a", "proj-a", "cn-hz", task_ids=()) == ()
    assert executed == []

    read_captures(FakeCursor(), "org-a", "proj-a", "cn-hz", task_ids=("ct-1", "ct-2", "ct-1"))
    assert len(executed) == 2
    sql = executed[0][0]
    assert "ANY(scope.task_ids)" in sql
    assert "LATERAL" not in sql
    assert "OR r.recording_id=m.recording_id" not in sql
    assert "LEFT JOIN ingest.continuous_recordings r_m" in sql
    assert "LEFT JOIN ingest.continuous_recordings r_u" in sql
    assert "scope AS NOT MATERIALIZED (" in sql
    assert "mcap_latest AS MATERIALIZED (" in sql
    assert "pending_outbox AS MATERIALIZED (" in sql
    assert "recording_episodes AS MATERIALIZED (" in sql
    assert "raw_episodes AS MATERIALIZED (" in sql
    assert "u.manifest_recording_id" in sql
    assert "m.error_code" in sql
    assert "report.rechecked_report_id" in sql
    assert "upload_document" not in sql
    assert "recording_document" not in sql
    assert "report_document" not in sql
    assert executed[0][1] == ("org-a", "proj-a", "cn-hz", ["ct-1", "ct-2"], None)

    executed.clear()
    assert read_captures(FakeCursor(), "org-a", "proj-a", "cn-hz", raw_source_ids=()) == ()
    assert executed == []

    read_captures(
        FakeCursor(),
        "org-a",
        "proj-a",
        "cn-hz",
        raw_source_ids=("rs-2", "rs-1", "rs-2"),
    )
    assert len(executed) == 2
    assert "ANY(scope.raw_source_ids)" in executed[0][0]
    assert executed[0][1] == ("org-a", "proj-a", "cn-hz", None, ["rs-2", "rs-1"])
    assert "raw_source_id = ANY(%s)" in executed[1][0]
    assert executed[1][1] == ("org-a", "proj-a", "cn-hz", ["rs-2", "rs-1"])


def test_governance_and_two_stage_acceptance_with_rollback() -> None:
    from hc_data_platform.collection_tasks.models import (
        CollectionTaskAcceptancePolicy,
        CollectionTaskDiversityPolicy,
        CollectionTaskGovernance,
        ProgressFacts,
    )
    repo = InMemoryCollectionTaskRepository()
    service = CollectionTaskService(repo)
    gov = CollectionTaskGovernance(
        diversity=CollectionTaskDiversityPolicy(max_venues_per_supplier_type=8, variation_batch_size=20),
        acceptance=CollectionTaskAcceptancePolicy(
            stage="PRODUCTION_SAMPLING",
            sampling_ratio=0.20,
            min_sample_count=10,
            rollback_pass_rate_threshold=0.85,
            pilot_feedback_sla_days=1,
            production_feedback_sla_days=3,
        ),
    )
    created = service.create(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        command=CreateCollectionTask(
            name="EGO 厨房整理",
            type="COLLECTION",
            scenario="kitchen",
            description="desc",
            governance=gov,
        ),
        idempotency_key="gov-task-1",
    ).record
    assert created.governance == gov

    # PATCH without governance leaves existing governance untouched
    patched = service.update(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=created.collection_task_id,
        if_match=service.etag(created),
        command=UpdateCollectionTask(description="updated only"),
    )
    assert patched.governance == gov

    # Case 1: Production sampling passing (9 approved / 1 returned = 90% >= 85%)
    facts_pass = ProgressFacts(
        as_of=created.created_at,
        received_package_count=100,
        pass_count=100,
        risk_count=0,
        reject_count=0,
        captured_duration_seconds=3600.0,
        duration_observed_package_count=100,
        manual_approved_count=18,
        manual_returned_count=2,
        manual_approved_duration_seconds=640.0,
        reason_code_counts={"REDLINE_AIR_MOTION": 2},
    )
    prog_pass = service._build_progress(patched, facts_pass)
    assert prog_pass.acceptance is not None
    assert prog_pass.acceptance.effective_stage == "PRODUCTION_SAMPLING"
    assert prog_pass.acceptance.rollback_triggered is False
    assert prog_pass.acceptance.sampling_target_count == 20
    assert prog_pass.acceptance.feedback_sla_days == 3
    assert prog_pass.acceptance.effective_billable_duration_seconds == 3240.0
    assert prog_pass.acceptance.reason_code_counts == {"REDLINE_AIR_MOTION": 2}

    # Case 2: Sampling drops below 85% (8/10 = 80% < 85%) -> triggers ROLLBACK_FULL
    facts_fail = facts_pass.model_copy(
        update={
            "manual_approved_count": 8,
            "manual_returned_count": 2,
            "manual_approved_duration_seconds": 300.0,
        }
    )
    prog_fail = service._build_progress(patched, facts_fail)
    assert prog_fail.acceptance is not None
    assert prog_fail.acceptance.effective_stage == "ROLLBACK_FULL"
    assert prog_fail.acceptance.rollback_triggered is True
    assert prog_fail.acceptance.feedback_sla_days == 1
    assert prog_fail.acceptance.effective_billable_duration_seconds == 300.0


def test_scene_fingerprint_mismatch_blocks_binding_existing_dataset() -> None:
    repository = InMemoryCollectionTaskRepository(
        assignable_datasets=(
            (ORGANIZATION_ID, "project-a", "dataset_shared_fp"),
            (ORGANIZATION_ID, "project-a", "dataset_other_fp"),
        )
    )
    service = CollectionTaskService(repository=repository)

    first = service.create(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        command=CreateCollectionTask(
            name="Calib A Task 1",
            type="COLLECTION",
            scenario="tabletop",
            dataset_id="dataset_shared_fp",
            target=CollectionTarget(package_count=5, scene_fingerprint="calib-v1"),
        ),
        idempotency_key="fp-t1",
    ).record
    assert first.target is not None and first.target.scene_fingerprint == "calib-v1"

    # Same fingerprint on same dataset succeeds.
    second = service.create(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        command=CreateCollectionTask(
            name="Calib A Task 2",
            type="COLLECTION",
            scenario="tabletop",
            dataset_id="dataset_shared_fp",
            target=CollectionTarget(package_count=5, scene_fingerprint="calib-v1"),
        ),
        idempotency_key="fp-t2",
    ).record
    assert second.dataset_id == "dataset_shared_fp"

    # Different fingerprint on same dataset is rejected with 409.
    with pytest.raises(ProblemException) as conflict:
        service.create(
            organization_id=ORGANIZATION_ID,
            project_id="project-a",
            command=CreateCollectionTask(
                name="Calib B Task",
                type="COLLECTION",
                scenario="tabletop",
                dataset_id="dataset_shared_fp",
                target=CollectionTarget(package_count=5, scene_fingerprint="calib-v2"),
            ),
            idempotency_key="fp-t3",
        )
    assert conflict.value.problem.status == 409
    assert_problem(conflict, "COLLECTION_TASK_SCENE_FINGERPRINT_MISMATCH")

    # Updating a task on dataset_shared_fp to a conflicting fingerprint is blocked.
    with pytest.raises(ProblemException) as upd_conflict:
        service.update(
            organization_id=ORGANIZATION_ID,
            project_id="project-a",
            collection_task_id=second.collection_task_id,
            command=UpdateCollectionTask(
                target=CollectionTarget(package_count=5, scene_fingerprint="calib-v2")
            ),
            if_match=service.etag(second),
        )
    assert upd_conflict.value.problem.status == 409
    assert_problem(upd_conflict, "COLLECTION_TASK_SCENE_FINGERPRINT_MISMATCH")

    # Sole task on dataset_other_fp can freely update its own scene_fingerprint.
    solo = service.create(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        command=CreateCollectionTask(
            name="Solo Task",
            type="COLLECTION",
            scenario="tabletop",
            dataset_id="dataset_other_fp",
            target=CollectionTarget(package_count=5, scene_fingerprint="calib-v2"),
        ),
        idempotency_key="fp-solo",
    ).record
    solo_updated = service.update(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=solo.collection_task_id,
        command=UpdateCollectionTask(
            target=CollectionTarget(package_count=5, scene_fingerprint="calib-v3")
        ),
        if_match=service.etag(solo),
    )
    assert solo_updated.target is not None and solo_updated.target.scene_fingerprint == "calib-v3"

    # Moving solo task onto dataset_shared_fp with conflicting calib-v3 is blocked.
    with pytest.raises(ProblemException) as move_conflict:
        service.update(
            organization_id=ORGANIZATION_ID,
            project_id="project-a",
            collection_task_id=solo_updated.collection_task_id,
            command=UpdateCollectionTask(dataset_id="dataset_shared_fp"),
            if_match=service.etag(solo_updated),
        )
    assert move_conflict.value.problem.status == 409
    assert_problem(move_conflict, "COLLECTION_TASK_SCENE_FINGERPRINT_MISMATCH")

    # Cancelling both active tasks on dataset_shared_fp frees the dataset for a new fingerprint.
    service.cancel(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=first.collection_task_id,
        if_match=service.etag(first),
        idempotency_key="fp-cancel-1",
    )
    service.cancel(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        collection_task_id=second.collection_task_id,
        if_match=service.etag(second),
        idempotency_key="fp-cancel-2",
    )
    after_cancel = service.create(
        organization_id=ORGANIZATION_ID,
        project_id="project-a",
        command=CreateCollectionTask(
            name="Fresh Calib C",
            type="COLLECTION",
            scenario="tabletop",
            dataset_id="dataset_shared_fp",
            target=CollectionTarget(package_count=5, scene_fingerprint="calib-v3"),
        ),
        idempotency_key="fp-t4",
    ).record
    assert after_cancel.target is not None and after_cancel.target.scene_fingerprint == "calib-v3"
