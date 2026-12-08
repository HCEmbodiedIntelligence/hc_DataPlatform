from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from hc_data_platform.dashboard.models import (
    DashboardSectionStatus,
    TaskAttainment,
    TaskIssueFinding,
    TaskPackageMainState,
    TaskProcessingStage,
)
from hc_data_platform.dashboard.repository import (
    InMemoryDashboardRepository,
    TaskStatusPackageFact,
    TaskStatusProjectionFacts,
    TaskStatusTaskFact,
)
from hc_data_platform.dashboard.service import DashboardService, _data_issues
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.capabilities import CAPABILITY_DASHBOARD_READ

NOW = datetime(2026, 8, 24, 8, tzinfo=timezone.utc)


def auth() -> AuthContext:
    return AuthContext(
        subject_id="operator-a",
        project_ids=frozenset({"project-a"}),
        region_codes=frozenset({"cn-east"}),
        scope_pairs=frozenset({("project-a", "cn-east")}),
        scoped_capabilities=frozenset({("project-a", CAPABILITY_DASHBOARD_READ)}),
    )


def task(
    task_id: str = "task-a",
    *,
    lifecycle: str = "ACTIVE",
    registered: int = 1,
    received: int = 1,
    target: int | None = None,
    duration_target: float | None = None,
    confirmed_duration: float = 0,
) -> TaskStatusTaskFact:
    return TaskStatusTaskFact(
        task_id=task_id,
        task_code="00000001",
        name=f"Task {task_id}",
        lifecycle=lifecycle,
        target_package_count=target,
        target_duration_seconds=duration_target,
        registered_count=registered,
        received_count=received,
        confirmed_duration_seconds=confirmed_duration,
    )


def test_duration_target_uses_only_confirmed_device_saved_facts() -> None:
    in_progress = status(
        package(),
        task_fact=task(duration_target=60, confirmed_duration=0),
    )
    attained = status(
        package(),
        task_fact=task(duration_target=60, confirmed_duration=60),
    )

    assert in_progress.attainment is TaskAttainment.IN_PROGRESS
    assert in_progress.task.device_progress.confirmed_duration_seconds == 0
    assert attained.attainment is TaskAttainment.ATTAINED


def package(**changes: object) -> TaskStatusPackageFact:
    base = TaskStatusPackageFact(
        task_id="task-a",
        rollout_id="rollout-a",
        data_package_id="package-a",
        rollout_status="RAW_COMMITTED",
        upload_status="RAW_COMMITTED",
        raw_committed=True,
    )
    return replace(base, **changes)


def test_discarded_conflict_is_counted_without_active_failure_or_waiting() -> None:
    result = status(
        package(
            resolution_status="DISCARDED",
            qc_status="PASS",
            alignment_status="READY",
            workflow_status="TECHNICAL_FAILED",
            workflow_error_code="ALIGNMENT_ATTEMPT_IMMUTABLE",
        )
    )
    assert result.qc.discarded == 1
    assert result.qc.reprocessing_conflicts == 0
    assert result.main_state_counts[TaskPackageMainState.DISCARDED] == 1
    assert result.blockers == ()
    assert result.standardization.lance_writing == 0


@pytest.mark.parametrize("status_field", ["resolution_status", "source_episode_status"])
@pytest.mark.parametrize("quality", [None, "PASS", "RISK", "REJECT"])
def test_discarded_data_closes_every_problem_counter_and_action(status_field, quality):
    removed = package(
        **{status_field: "DISCARDED"},
        verification_status="RAW_VERIFIED",
        qc_status=quality,
        alignment_status="ABORTED",
        workflow_status="TECHNICAL_FAILED",
        workflow_stage="alignment",
        workflow_error_code="OLD_FAILURE",
    )
    result = status(removed)
    assert result.qc.discarded == 1
    assert (result.qc.waiting, result.qc.passed, result.qc.risk, result.qc.rejected) == (0, 0, 0, 0)
    assert result.standardization.isolated_by_quality == 0
    assert result.blocker_count == 0
    assert [action.action for action in result.actions] == ["VIEW_TASK"]
    assert all(
        not (stage.waiting or stage.running or stage.failed or stage.blocked)
        for stage in result.stages
    )
    sibling = package(rollout_id="sibling", data_package_id="other", qc_status="REJECT")
    assert [issue.rollout_id for issue in _data_issues((removed, sibling))] == ["sibling"]


def test_commit_projection_failure_is_not_reported_as_an_alignment_failure():
    failed = package(
        qc_status="PASS",
        alignment_status="READY",
        workflow_status="TECHNICAL_FAILED",
        workflow_stage="episode_commit",
        workflow_error_code="DATASET_INGEST_PROJECTION_CONFLICT",
    )
    result = status(failed)
    assert result.standardization.alignment_failed == 0
    assert result.standardization.lance_failed == 1
    assert result.blockers[0].label == "数据集登记失败"
    assert _data_issues((failed,))[0].label == "数据集登记失败"


def status(
    package_fact: TaskStatusPackageFact,
    *,
    task_fact: TaskStatusTaskFact | None = None,
) -> object:
    repository = InMemoryDashboardRepository(
        task_status_projection=TaskStatusProjectionFacts(
            tasks=(task_fact or task(),),
            packages=(package_fact,),
        )
    )
    return (
        DashboardService(repository, clock=lambda: NOW)
        .task_status(
            auth=auth(),
            project_id="project-a",
            region_code="cn-east",
        )
        .selected
    )


@pytest.mark.parametrize(
    ("fact", "expected"),
    (
        (
            package(rollout_status="REGISTERED", upload_status="REGISTERED", raw_committed=False),
            TaskPackageMainState.REGISTERED,
        ),
        (package(verification_status=None), TaskPackageMainState.RAW_RECEIVED),
        (
            package(
                verification_status="REJECTED",
                verification_reason_code="MCAP_FOOTER_MISSING",
            ),
            TaskPackageMainState.VALIDATION_FAILED,
        ),
        (
            package(verification_status="RAW_VERIFIED", qc_status="PASS"),
            TaskPackageMainState.STANDARDIZATION_WAITING,
        ),
        (
            package(verification_status="RAW_VERIFIED", qc_status="RISK"),
            TaskPackageMainState.QC_RISK,
        ),
        (
            package(verification_status="RAW_VERIFIED", qc_status="REJECT"),
            TaskPackageMainState.QC_REJECT,
        ),
        (
            package(
                verification_status="RAW_VERIFIED",
                qc_status="PASS",
                workflow_status="RUNNING",
                workflow_stage="alignment",
            ),
            TaskPackageMainState.ALIGNING,
        ),
        (
            package(
                verification_status="RAW_VERIFIED",
                qc_status="PASS",
                alignment_status="READY",
                workflow_status="RUNNING",
                workflow_stage="lance_commit",
            ),
            TaskPackageMainState.LANCE_WRITING,
        ),
        (
            package(
                verification_status="RAW_VERIFIED",
                qc_status="PASS",
                alignment_status="ABORTED",
                workflow_status="TECHNICAL_FAILED",
                workflow_stage="alignment",
                workflow_error_code="ALIGNMENT_IO_ERROR",
            ),
            TaskPackageMainState.ALIGNMENT_FAILED,
        ),
        (
            package(
                verification_status="RAW_VERIFIED",
                qc_status="PASS",
                alignment_status="READY",
                workflow_status="TECHNICAL_FAILED",
                workflow_stage="lance_commit",
                workflow_error_code="LANCE_WRITE_FAILED",
            ),
            TaskPackageMainState.LANCE_FAILED,
        ),
        (
            package(
                verification_status="RAW_VERIFIED",
                qc_status="PASS",
                alignment_status="READY",
                lance_ready=True,
            ),
            TaskPackageMainState.STANDARDIZED_READY,
        ),
    ),
)
def test_each_package_has_one_current_main_state(
    fact: TaskStatusPackageFact,
    expected: TaskPackageMainState,
) -> None:
    selected = status(fact)
    assert selected is not None
    assert selected.main_state_counts == {expected: 1}


def test_raw_structure_failure_is_not_qc_reject_and_has_diagnostic_action() -> None:
    selected = status(
        package(
            verification_status="REJECTED",
            verification_reason_code="MCAP_FOOTER_MISSING",
        )
    )
    assert selected is not None
    assert selected.qc.rejected == 0
    assert selected.qc.waiting == 0
    assert selected.blockers[0].category == "RAW_VALIDATION"
    assert selected.blockers[0].reason_code == "MCAP_FOOTER_MISSING"
    assert selected.actions[0].action == "VIEW_RAW_DIAGNOSTICS"


@pytest.mark.parametrize("batch_status", [None, "PENDING", "RUNNING", "PARTIALLY_FAILED"])
def test_reprocessing_conflict_is_distinct_from_duplicate_upload_and_lance_failure(
    batch_status: str | None,
) -> None:
    conflict = package(
        qc_status="PASS",
        alignment_status="READY",
        workflow_status="TECHNICAL_FAILED",
        workflow_stage="ingest_processing",
        workflow_error_code="ALIGNMENT_ATTEMPT_IMMUTABLE",
        alignment_attempt_id="immutable-attempt",
        source_import_id="source-import",
        source_episode_index=10,
        source_episode_status="FAILED",
        source_processing_status=batch_status,
    )
    repository = InMemoryDashboardRepository(
        task_status_projection=TaskStatusProjectionFacts(tasks=(task(),), packages=(conflict,))
    )
    result = DashboardService(repository, clock=lambda: NOW).task_status(
        auth=auth(), project_id="project-a", region_code="cn-east"
    )
    selected = result.selected
    assert selected is not None
    assert selected.qc.duplicate == 0
    assert selected.qc.reprocessing_conflicts == 1
    assert selected.qc.passed == 1
    assert selected.blocker_count == selected.standardization.lance_failed == 0
    assert selected.standardization.ready == 0
    assert selected.main_state_counts == {TaskPackageMainState.REPROCESSING_CONFLICT: 1}
    assert selected.stages[3].succeeded == 1
    assert all(stage.isolated == 1 for stage in selected.stages[4:])
    (issue,) = result.pipeline.issues
    assert issue.category == "PROCESSING_CONFLICT"
    assert issue.stage is TaskProcessingStage.STANDARDIZATION
    assert issue.label == "处理结果冲突"
    assert issue.source_episode_index == 10
    assert issue.source_import_id == "source-import"
    assert issue.duplicate_of_rollout_id is None
    assert issue.alignment_attempt_id == "immutable-attempt"
    assert not issue.lance_ready

    actual_failure = status(replace(conflict, workflow_error_code="LANCE_WRITE_FAILED"))
    assert actual_failure.blocker_count == 1
    assert actual_failure.standardization.lance_failed == 1
    assert actual_failure.qc.reprocessing_conflicts == 0
    ready = status(replace(conflict, lance_ready=True))
    assert ready.standardization.ready == 1
    assert ready.qc.reprocessing_conflicts == 0
    risky = status(replace(conflict, qc_status="RISK"))
    assert risky.qc.risk == 1
    assert risky.qc.reprocessing_conflicts == 0

    pre_lance_failure = status(replace(conflict, workflow_error_code="INGEST_PROCESSING_FAILED"))
    assert pre_lance_failure.standardization.lance_failed == 0
    assert pre_lance_failure.main_state_counts == {TaskPackageMainState.ALIGNMENT_FAILED: 1}
    retried = status(
        replace(conflict, source_episode_status="PENDING", source_processing_status="RUNNING")
    )
    assert retried.standardization.waiting == 1
    assert retried.qc.reprocessing_conflicts == retried.standardization.lance_failed == 0


def test_quality_issue_details_are_filtered_to_the_selected_task_and_episode() -> None:
    finding = TaskIssueFinding(
        code="QC_IMAGE_BLACK",
        severity="warning",
        message="Black frame ratio exceeds limit",
        topic="/camera/wrist_right/image",
        observed=0.03,
        threshold=0.02,
        start_ns=1_000_000_000,
        end_ns=2_000_000_000,
    )
    repository = InMemoryDashboardRepository(
        task_status_projection=TaskStatusProjectionFacts(
            tasks=(task(), task("task-b")),
            packages=(
                package(
                    qc_status="RISK",
                    source_import_id="import-a",
                    source_episode_index=0,
                    quality_findings=(finding,),
                ),
                package(task_id="task-b", rollout_id="other-rollout", qc_status="RISK"),
            ),
        )
    )
    result = DashboardService(repository, clock=lambda: NOW).task_status(
        auth=auth(), project_id="project-a", region_code="cn-east", task_id="task-a"
    )
    (issue,) = result.pipeline.issues
    assert result.pipeline.qc.risk == 1
    assert issue.rollout_id == "rollout-a"
    assert issue.stage is TaskProcessingStage.AUTOMATIC_VALIDATION
    assert issue.source_episode_index == 0
    assert issue.findings == (finding,)


def test_reclassified_quality_does_not_hide_22_unfinished_episodes() -> None:
    ready = tuple(
        package(
            rollout_id=f"ready-{i}",
            data_package_id=f"ready-{i}",
            qc_status="PASS",
            lance_ready=True,
            source_episode_status="READY",
        )
        for i in range(132)
    )
    stopped = tuple(
        package(
            rollout_id=f"stopped-{i}",
            data_package_id=f"stopped-{i}",
            qc_status="PASS",
            workflow_status="QUALITY_RISK",
            source_episode_status="FAILED",
            source_processing_status="PARTIALLY_FAILED",
        )
        for i in range(21)
    )
    conflict = package(
        qc_status="PASS",
        workflow_status="TECHNICAL_FAILED",
        workflow_error_code="ALIGNMENT_ATTEMPT_IMMUTABLE",
        alignment_status="READY",
        source_episode_status="FAILED",
        source_processing_status="PARTIALLY_FAILED",
    )
    repository = InMemoryDashboardRepository(
        task_status_projection=TaskStatusProjectionFacts(
            tasks=(task(registered=154, received=154),), packages=(*ready, *stopped, conflict)
        )
    )
    result = DashboardService(repository, clock=lambda: NOW).task_status(
        auth=auth(), project_id="project-a", region_code="cn-east"
    )
    assert result.pipeline.package_count == result.pipeline.qc.passed == 154
    assert result.pipeline.qc.duplicate == 0
    assert result.pipeline.qc.reprocessing_conflicts == 1
    standardization = result.pipeline.stages[4]
    assert standardization.succeeded == 132
    assert standardization.blocked == 21
    assert standardization.isolated == 1
    assert standardization.waiting == standardization.failed == 0
    assert len(result.pipeline.issues) == 22
    assert sum(issue.category == "RESUME_REQUIRED" for issue in result.pipeline.issues) == 21
    assert sum(issue.category == "PROCESSING_CONFLICT" for issue in result.pipeline.issues) == 1
    assert result.selected.standardization.resume_required == 21
    assert result.selected.blocker_count == 21


@pytest.mark.parametrize("workflow_status", ("QUALITY_RISK", "QUALITY_REJECTED", None))
def test_stopped_processing_is_visible_until_retried_or_committed(
    workflow_status: str | None,
) -> None:
    stopped = package(
        qc_status="PASS",
        workflow_status=workflow_status,
        source_episode_status="FAILED",
        source_processing_status="PARTIALLY_FAILED",
    )
    assert status(stopped).standardization.resume_required == 1
    assert status(replace(stopped, lance_ready=True)).standardization.resume_required == 0
    assert status(replace(stopped, qc_status="RISK")).qc.risk == 1
    assert status(replace(stopped, qc_status="RISK")).standardization.resume_required == 0
    retried = status(
        replace(stopped, source_episode_status="PENDING", source_processing_status="RUNNING")
    )
    assert retried.standardization.resume_required == 0
    assert retried.standardization.waiting == 1
    assert retried.blocker_count == 0


@pytest.mark.parametrize("outcome", ("RISK", "REJECT"))
def test_quality_findings_are_isolated_without_blocking_the_task(outcome: str) -> None:
    selected = status(package(verification_status="RAW_VERIFIED", qc_status=outcome))
    assert selected is not None
    assert selected.standardization.isolated_by_quality == 1
    assert selected.standardization.ready == 0
    assert selected.blocker_count == 0
    assert selected.blockers == ()
    assert selected.actions[0].action == "VIEW_QC_ANOMALIES"
    assert selected.actions[0].deep_link == "/manual/issues?source=AUTO_QC"
    assert all(action.action != "RETRY_TECHNICAL_PROCESSING" for action in selected.actions)


def test_historical_duplicate_source_episode_is_closed_without_current_problems() -> None:
    selected = status(
        package(
            duplicate_of_rollout_id="rollout-canonical",
            verification_status="RAW_VERIFIED",
            qc_status="PASS",
            lance_ready=True,
            workflow_status="TECHNICAL_FAILED",
            workflow_stage="lance",
            workflow_error_code="DUPLICATE_HISTORY_FAILURE",
        )
    )
    assert selected is not None
    assert selected.qc.duplicate == 1
    assert selected.qc.passed == 0
    assert selected.standardization.ready == 0
    assert selected.standardization.isolated_by_quality == 0
    assert selected.blocker_count == 0
    assert selected.blockers == ()
    assert selected.actions[0].action == "VIEW_TASK"
    downstream = {
        item.stage: item
        for item in selected.stages
        if item.stage
        in {
            TaskProcessingStage.AUTOMATIC_VALIDATION,
            TaskProcessingStage.STANDARDIZATION,
            TaskProcessingStage.ANNOTATION,
            TaskProcessingStage.REVIEW,
            TaskProcessingStage.PUBLICATION,
        }
    }
    assert all(item.isolated == 1 for item in downstream.values())


def test_qc_pass_with_alignment_failure_keeps_qc_pass_fact() -> None:
    selected = status(
        package(
            verification_status="RAW_VERIFIED",
            qc_status="PASS",
            alignment_status="ABORTED",
            workflow_status="TECHNICAL_FAILED",
            workflow_stage="alignment",
        )
    )
    assert selected is not None
    assert selected.qc.passed == 1
    assert selected.qc.rejected == 0
    assert selected.standardization.alignment_failed == 1
    assert selected.blockers[0].category == "TECHNICAL"


def test_multiple_tasks_require_explicit_selection_and_preserve_individual_cohorts() -> None:
    repository = InMemoryDashboardRepository(
        task_status_projection=TaskStatusProjectionFacts(
            tasks=(task("task-a"), task("task-b")),
            packages=(
                package(),
                package(task_id="task-b", rollout_id="rollout-b", data_package_id="package-b"),
            ),
        )
    )
    service = DashboardService(repository, clock=lambda: NOW)
    unselected = service.task_status(auth=auth(), project_id="project-a", region_code="cn-east")
    assert unselected.selected is None
    assert unselected.selected_task_id is None
    assert unselected.pipeline.task_count == 2
    assert unselected.pipeline.package_count == 2
    assert all(
        sum(
            (
                stage.not_started,
                stage.waiting,
                stage.running,
                stage.succeeded,
                stage.risk,
                stage.isolated,
                stage.blocked,
                stage.failed,
                stage.unavailable,
            )
        )
        == 2
        for stage in unselected.pipeline.stages
    )
    assert unselected.pipeline.stages[0].succeeded == 2
    assert unselected.pipeline.stages[2].succeeded == 2

    selected = service.task_status(
        auth=auth(), project_id="project-a", region_code="cn-east", task_id="task-b"
    )
    assert selected.selected_task_id == "task-b"
    assert selected.selected is not None
    assert selected.pipeline.task_count == 1
    assert selected.pipeline.package_count == 1
    assert sum(selected.selected.main_state_counts.values()) == 1


def test_attainment_does_not_close_active_lifecycle() -> None:
    selected = status(
        package(verification_status="RAW_VERIFIED", qc_status="PASS"),
        task_fact=task(target=1, lifecycle="ACTIVE"),
    )
    assert selected is not None
    assert selected.attainment is TaskAttainment.ATTAINED
    assert selected.task.lifecycle.value == "ACTIVE"
    assert selected.actions[-1].action == "CLOSE_TASK"


def test_missing_fact_source_is_partial_not_a_fabricated_zero() -> None:
    repository = InMemoryDashboardRepository(
        task_status_projection=TaskStatusProjectionFacts(
            tasks=(task(),),
            packages=(package(verification_status="RAW_VERIFIED"),),
            unavailable_sources=("quality_rollout_summaries",),
        )
    )
    response = DashboardService(repository, clock=lambda: NOW).task_status(
        auth=auth(), project_id="project-a", region_code="cn-east"
    )
    assert response.section.status is DashboardSectionStatus.PARTIAL
    assert response.selected is not None
    assert response.selected.qc.unavailable == 1


def test_missing_durable_workflow_outcome_is_unknown_not_lance_success_or_failure() -> None:
    repository = InMemoryDashboardRepository(
        task_status_projection=TaskStatusProjectionFacts(
            tasks=(task(),),
            packages=(
                package(
                    verification_status="RAW_VERIFIED",
                    qc_status="PASS",
                    alignment_status="READY",
                    technical_state_available=False,
                ),
            ),
            unavailable_sources=("workflow_execution_state",),
        )
    )
    response = DashboardService(repository, clock=lambda: NOW).task_status(
        auth=auth(), project_id="project-a", region_code="cn-east"
    )
    assert response.section.status is DashboardSectionStatus.PARTIAL
    assert response.selected is not None
    assert response.selected.main_state_counts == {TaskPackageMainState.UNKNOWN: 1}
    assert response.selected.standardization.unavailable == 1


def test_recording_queries_push_collection_task_id_filter_when_selected() -> None:
    from hc_data_platform.dashboard.recording_projection import (
        read_recording_findings,
        read_recording_workflows,
    )

    executed: list[tuple[str, tuple[object, ...]]] = []

    class _Cursor:
        def execute(self, query: str, params: tuple[object, ...] = ()) -> None:
            executed.append((query, params))

        def fetchall(self) -> list[tuple[object, ...]]:
            return []

    cursor = _Cursor()
    assert read_recording_workflows(cursor, "org-a", "project-a", "cn-east", task_id="task-9") == {}
    assert read_recording_findings(cursor, "org-a", "project-a", "cn-east", task_id="task-9") == {}
    assert len(executed) == 2

    wf_sql, wf_params = executed[0]
    assert "r.collection_task_id=%s" in wf_sql
    assert wf_params == ("org-a", "project-a", "cn-east", "task-9", "task-9")

    rf_sql, rf_params = executed[1]
    assert rf_sql.count("r.collection_task_id=%s") == 2
    assert "JOIN ingest.continuous_recordings r" in rf_sql
    assert "p.status IN ('QC_FAILED', 'READY')" in rf_sql
    assert "jsonb_build_object" in rf_sql
    assert "findings_summary" in rf_sql
    assert "r.quality_report_id" in rf_sql
    assert "rechecked_report_id" in rf_sql
    assert "report_document" not in rf_sql
    assert "recording_document" not in rf_sql
    assert rf_params == ("org-a", "project-a", "cn-east", "task-9", "task-9") * 2


def test_read_recording_findings_decodes_projected_json_object() -> None:
    from hc_data_platform.dashboard.recording_projection import read_recording_findings

    class _Cursor:
        def execute(self, _query: str, _params: tuple[object, ...] = ()) -> None:
            return None

        def fetchall(self) -> list[tuple[object, ...]]:
            return [
                (
                    "rec-1",
                    {
                        "quality_report": {
                            "findings": [
                                {
                                    "code": "CONSECUTIVE_FRAMES_MISSING",
                                    "severity": "ERROR",
                                    "message": "missing frames",
                                    "topic": "/camera/front",
                                    "start_ns": 10,
                                    "end_ns": 20,
                                    "observed": 5,
                                    "threshold": 2,
                                },
                                {
                                    "code": "INFO_ONLY",
                                    "severity": "INFO",
                                    "message": "ignored",
                                },
                            ]
                        },
                        "finding_codes": ["CONSECUTIVE_FRAMES_MISSING", "QUALITY_RISK"],
                    },
                )
            ]

    findings = read_recording_findings(_Cursor(), "org-a", "project-a", "cn-east")
    assert list(findings) == ["rec-1"]
    assert [item.code for item in findings["rec-1"]] == [
        "CONSECUTIVE_FRAMES_MISSING",
        "QUALITY_RISK",
    ]
    assert findings["rec-1"][1].message == "自动检查存在风险项"


def test_postgres_task_status_projection_reuses_connection_caches_ttl_and_audits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hc_data_platform.core.context import (
        RequestContext,
        bind_request_context,
        reset_request_context,
    )
    from hc_data_platform.dashboard import postgres as dashboard_pg
    from hc_data_platform.dashboard.repository import DashboardScope

    connect_calls = 0
    executed_queries: list[str] = []
    audit_inserts: list[str] = []
    now_mono = [100.0]

    class _Cursor:
        description: list[tuple[str]] | None = None

        def __init__(self) -> None:
            self._rows: list[tuple[object, ...]] = []

        def execute(self, query: str, params: tuple[object, ...] = ()) -> None:
            executed_queries.append(query)
            if "INSERT INTO core.audit_events" in query:
                audit_inserts.append(str(params[7]))
                self.description = None
                self._rows = []
            elif "set_config" in query:
                self.description = [("set_config",)]
                self._rows = [("1500",)]
            elif "FROM collection_tasks.collection_tasks" in query:
                self.description = [
                    ("task_id",),
                    ("task_code",),
                    ("name",),
                    ("lifecycle",),
                    ("target_package_count",),
                    ("target_duration_seconds",),
                    ("registered_count",),
                    ("received_count",),
                    ("device_captured_count",),
                    ("device_saved_count",),
                    ("confirmed_duration_seconds",),
                ]
                self._rows = [("task-a", "00000001", "Task A", "ACTIVE", 1, None, 1, 1, 0, 0, 0.0)]
            else:
                self.description = []
                self._rows = []

        def fetchall(self) -> list[tuple[object, ...]]:
            return self._rows

        def close(self) -> None:
            return None

    class _Conn:
        def cursor(self) -> _Cursor:
            return _Cursor()

        def commit(self) -> None:
            return None

        def rollback(self) -> None:
            return None

        def close(self) -> None:
            return None

    def factory() -> _Conn:
        nonlocal connect_calls
        connect_calls += 1
        return _Conn()

    monkeypatch.setattr(
        "hc_data_platform.collection_tasks.captures.read_captures",
        lambda *_args, **_kwargs: (),
    )
    monkeypatch.setattr(
        "hc_data_platform.dashboard.recording_projection.read_preparation_problems",
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        "hc_data_platform.dashboard.recording_projection.read_recording_findings",
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        "hc_data_platform.dashboard.recording_projection.read_recording_workflows",
        lambda *_args, **_kwargs: {},
    )

    monkeypatch.setattr(
        "hc_data_platform.collection_tasks.captures.read_captures",
        lambda *_args, **_kwargs: (),
    )
    monkeypatch.setattr(
        "hc_data_platform.dashboard.recording_projection.read_preparation_problems",
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        "hc_data_platform.dashboard.recording_projection.read_recording_findings",
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        "hc_data_platform.dashboard.recording_projection.read_recording_workflows",
        lambda *_args, **_kwargs: {},
    )

    repo = dashboard_pg.PostgresDashboardRepository(
        factory,
        task_status_cache_ttl_seconds=10.0,
        monotonic_clock=lambda: now_mono[0],
    )
    service = DashboardService(repo, clock=lambda: NOW)
    actor_a = auth()
    actor_b = AuthContext(
        subject_id="operator-b",
        project_ids=frozenset({"project-a"}),
        region_codes=frozenset({"cn-east"}),
        scope_pairs=frozenset({("project-a", "cn-east")}),
        scoped_capabilities=frozenset({("project-a", CAPABILITY_DASHBOARD_READ)}),
    )

    token = bind_request_context(
        RequestContext(
            organization_id="org-a",
            project_id="project-a",
            region_code="cn-east",
            subject_id="operator-a",
        )
    )
    try:
        # 1st call: cache miss -> opens 1 read connection + 1 audit connection
        service.task_status(auth=actor_a, project_id="project-a", region_code="cn-east")
        assert connect_calls == 2
        assert len(audit_inserts) == 1

        # 2nd call within TTL: cache hit (0 read connections) + still writes audit (total +1)
        now_mono[0] = 105.0
        service.task_status(auth=actor_a, project_id="project-a", region_code="cn-east")
        assert connect_calls == 3
        assert len(audit_inserts) == 2

        # Different task_id bypasses cache key
        repo.task_status_projection(
            auth=actor_a,
            scope=DashboardScope("operator-a", "project-a", "cn-east"),
            task_id="task-a",
        )
        assert connect_calls == 4

        # After TTL expiry: cache miss
        now_mono[0] = 111.0
        repo.task_status_projection(
            auth=actor_a,
            scope=DashboardScope("operator-a", "project-a", "cn-east"),
        )
        assert connect_calls == 5

        # Different principal bypasses cache key
        repo.task_status_projection(
            auth=actor_b,
            scope=DashboardScope("operator-b", "project-a", "cn-east"),
        )
        assert connect_calls == 6
    finally:
        reset_request_context(token)



def test_postgres_task_status_timeout_override_and_cold_cache_singleflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import time

    from hc_data_platform.core.context import (
        RequestContext,
        bind_request_context,
        reset_request_context,
    )
    from hc_data_platform.dashboard import postgres as dashboard_pg
    from hc_data_platform.dashboard.repository import DashboardScope

    connect_calls = 0
    timeouts_seen: list[tuple[object, ...]] = []
    entered_query = threading.Event()
    release_query = threading.Event()
    should_fail = [True]

    class _Cursor:
        description: list[tuple[str]] | None = None

        def __init__(self) -> None:
            self._rows: list[tuple[object, ...]] = []

        def execute(self, query: str, params: tuple[object, ...] = ()) -> None:
            if "set_config('statement_timeout'" in query:
                timeouts_seen.append(params)
                self._rows = []
                return
            if "confirmed_duration_seconds" in query:
                entered_query.set()
                assert release_query.wait(timeout=5.0)
                if should_fail[0]:
                    raise RuntimeError("boom during cold load")
                self.description = [
                    ("task_id",),
                    ("task_code",),
                    ("name",),
                    ("lifecycle",),
                    ("target_package_count",),
                    ("target_duration_seconds",),
                    ("registered_count",),
                    ("received_count",),
                    ("device_captured_count",),
                    ("device_saved_count",),
                    ("confirmed_duration_seconds",),
                ]
                self._rows = [
                    ("task-a", "00000001", "Task A", "ACTIVE", 1, None, 0, 0, 0, 0, 0.0)
                ]
                return
            self.description = []
            self._rows = []

        def fetchall(self) -> list[tuple[object, ...]]:
            return self._rows

        def close(self) -> None:
            return None

    class _Conn:
        def cursor(self) -> _Cursor:
            return _Cursor()

        def close(self) -> None:
            return None

    def factory() -> _Conn:
        nonlocal connect_calls
        connect_calls += 1
        return _Conn()

    with pytest.raises(ValueError, match="between 100 and 60000"):
        dashboard_pg.PostgresDashboardRepository(
            factory, task_status_statement_timeout_ms=50
        )

    repo = dashboard_pg.PostgresDashboardRepository(
        factory,
        statement_timeout_ms=1500,
        task_status_cache_ttl_seconds=10.0,
    )
    actor_a = auth()
    scope = DashboardScope("operator-a", "project-a", "cn-east")

    def call_projection(results: list[object], idx: int) -> None:
        token = bind_request_context(
            RequestContext(
                organization_id="org-a",
                project_id="project-a",
                region_code="cn-east",
                subject_id="operator-a",
            )
        )
        try:
            results[idx] = repo.task_status_projection(auth=actor_a, scope=scope)
        except BaseException as exc:  # noqa: BLE001
            results[idx] = exc
        finally:
            reset_request_context(token)

    # Leader failure wakes concurrent waiter and cleans inflight map
    failed_results: list[object] = [None, None]
    t1 = threading.Thread(target=call_projection, args=(failed_results, 0))
    t2 = threading.Thread(target=call_projection, args=(failed_results, 1))
    t1.start()
    assert entered_query.wait(timeout=5.0)
    t2.start()
    time.sleep(0.02)
    release_query.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert connect_calls == 1
    assert isinstance(failed_results[0], RuntimeError)
    assert failed_results[1] is failed_results[0]
    assert repo._task_status_inflight == {}

    # Retry succeeds and coalesces 2 concurrent cold-cache callers onto 1 DB connection
    should_fail[0] = False
    entered_query.clear()
    release_query.clear()
    ok_results: list[object] = [None, None]
    t3 = threading.Thread(target=call_projection, args=(ok_results, 0))
    t4 = threading.Thread(target=call_projection, args=(ok_results, 1))
    t3.start()
    assert entered_query.wait(timeout=5.0)
    t4.start()
    time.sleep(0.02)
    release_query.set()
    t3.join(timeout=5.0)
    t4.join(timeout=5.0)
    assert connect_calls == 2
    assert timeouts_seen == [("15000",), ("15000",)]
    assert ok_results[0] == ok_results[1]
    assert len(ok_results[0].tasks) == 1  # type: ignore[union-attr]


def test_load_task_status_projection_skips_findings_and_workflows_when_tasks_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hc_data_platform.core.context import (
        RequestContext,
        bind_request_context,
        reset_request_context,
    )
    from hc_data_platform.dashboard import postgres as dashboard_pg
    from hc_data_platform.dashboard.repository import DashboardScope

    class _Cursor:
        description: list[tuple[str]] | None = None

        def execute(self, _query: str, _params: object = None) -> None:
            return None

        def fetchall(self) -> list[object]:
            return []

        def close(self) -> None:
            return None

    class _Conn:
        def cursor(self) -> _Cursor:
            return _Cursor()

        def rollback(self) -> None:
            return None

        def close(self) -> None:
            return None

    findings_calls = 0
    workflows_calls = 0

    def fail_findings(*_args: object, **_kwargs: object) -> dict[str, object]:
        nonlocal findings_calls
        findings_calls += 1
        raise AssertionError("read_recording_findings must not run when visible_task_ids is empty")

    def fail_workflows(*_args: object, **_kwargs: object) -> dict[str, object]:
        nonlocal workflows_calls
        workflows_calls += 1
        raise AssertionError("read_recording_workflows must not run when visible_task_ids is empty")

    monkeypatch.setattr(
        "hc_data_platform.collection_tasks.captures.read_captures",
        lambda *_args, **_kwargs: (),
    )
    monkeypatch.setattr(
        "hc_data_platform.dashboard.recording_projection.read_preparation_problems",
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        "hc_data_platform.dashboard.recording_projection.read_recording_findings",
        fail_findings,
    )
    monkeypatch.setattr(
        "hc_data_platform.dashboard.recording_projection.read_recording_workflows",
        fail_workflows,
    )

    repo = dashboard_pg.PostgresDashboardRepository(lambda: _Conn())
    token = bind_request_context(
        RequestContext(
            organization_id="org-a",
            project_id="project-a",
            region_code="cn-east",
            subject_id="operator-a",
        )
    )
    try:
        projection = repo.task_status_projection(
            auth=auth(),
            scope=DashboardScope("operator-a", "project-a", "cn-east"),
        )
    finally:
        reset_request_context(token)

    assert findings_calls == 0
    assert workflows_calls == 0
    assert projection.tasks == ()
    assert projection.packages == ()
