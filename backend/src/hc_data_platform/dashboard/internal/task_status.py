"""Pure task pipeline status, stage count, blocker, and action helpers."""

from __future__ import annotations

from datetime import timedelta
from typing import Literal, cast
from urllib.parse import quote

from hc_data_platform.ingest.problem_lifecycle import is_discarded
from hc_data_platform.ingest.processing_status import processing_interruption
from hc_data_platform.quality.processing_errors import MCAP_ASSET_CONFLICT

from ..models import (
    TASK_PROCESSING_STAGES,
    SelectedTaskStatus,
    TaskAttainment,
    TaskDataIssue,
    TaskDeviceProgress,
    TaskLifecycle,
    TaskPackageMainState,
    TaskPipelineStatus,
    TaskProcessingStage,
    TaskQcCounts,
    TaskStageCounts,
    TaskStandardizationCounts,
    TaskStatusAction,
    TaskStatusBlocker,
    TaskStatusListItem,
    TaskStatusTarget,
)
from ..repository import (
    TaskStatusPackageFact,
    TaskStatusProjectionFacts,
    TaskStatusTaskFact,
)

MAX_QUERY_WINDOW = timedelta(days=31)


def _task_list_item(fact: TaskStatusTaskFact) -> TaskStatusListItem:
    target = (
        None
        if fact.target_package_count is None and fact.target_duration_seconds is None
        else TaskStatusTarget(
            package_count=fact.target_package_count,
            duration_seconds=fact.target_duration_seconds,
        )
    )
    return TaskStatusListItem(
        task_id=fact.task_id,
        task_code=fact.task_code.strip(),
        name=fact.name,
        lifecycle=TaskLifecycle(fact.lifecycle),
        target=target,
        registered_count=fact.registered_count,
        received_count=fact.received_count,
        device_progress=TaskDeviceProgress(
            source="DEVICE_ATTESTED_FACT",
            captured_count=fact.device_captured_count,
            saved_count=fact.device_saved_count,
            confirmed_duration_seconds=fact.confirmed_duration_seconds,
        ),
    )


def _processing_interruption(fact: TaskStatusPackageFact) -> str | None:
    return processing_interruption(
        qc_status=fact.qc_status,
        lance_ready=fact.lance_ready,
        workflow_status=fact.workflow_status,
        workflow_error_code=fact.workflow_error_code,
        alignment_status=fact.alignment_status,
        source_episode_status=fact.source_episode_status,
        source_processing_status=fact.source_processing_status,
        resolution_status=fact.resolution_status,
        duplicate_of_rollout_id=fact.duplicate_of_rollout_id,
    )


def _is_reprocessing_conflict(fact: TaskStatusPackageFact) -> bool:
    return _processing_interruption(fact) == "PROCESSING_CONFLICT"


def _package_main_state(fact: TaskStatusPackageFact) -> TaskPackageMainState:
    if _discarded(fact):
        return TaskPackageMainState.DISCARDED
    if fact.duplicate_of_rollout_id is not None:
        return TaskPackageMainState.DUPLICATE
    if fact.published:
        return TaskPackageMainState.PUBLISHED
    if fact.annotation_task_id is not None:
        if fact.annotation_status == "APPROVED":
            return TaskPackageMainState.PUBLISH_PENDING
        if fact.annotation_status == "SUBMITTED":
            return TaskPackageMainState.REVIEW_PENDING
        return TaskPackageMainState.ANNOTATING
    if fact.lance_ready:
        return TaskPackageMainState.STANDARDIZED_READY
    if fact.qc_status == "RISK":
        return TaskPackageMainState.QC_RISK
    if fact.qc_status == "REJECT":
        return TaskPackageMainState.QC_REJECT
    if _is_reprocessing_conflict(fact):
        return TaskPackageMainState.REPROCESSING_CONFLICT
    if _processing_interruption(fact) == "RESUME_REQUIRED":
        return TaskPackageMainState.PROCESSING_RESUME_REQUIRED
    if fact.qc_status == "PASS" and (
        fact.resolution_status in {"PENDING", "RUNNING"}
        or (
            fact.source_episode_status == "PENDING"
            and fact.source_processing_status in {"PENDING", "RUNNING"}
        )
    ):
        return TaskPackageMainState.STANDARDIZATION_WAITING
    if fact.source_episode_status == "FAILED" and fact.qc_status is None:
        return TaskPackageMainState.VALIDATION_FAILED
    if not fact.technical_state_available and fact.qc_status == "PASS":
        return TaskPackageMainState.UNKNOWN
    if fact.workflow_status == "RUNNING":
        stage = (fact.workflow_stage or "").lower()
        if "lance" in stage or stage == "episode_commit":
            return TaskPackageMainState.LANCE_WRITING
        if "align" in stage:
            return TaskPackageMainState.ALIGNING
    if fact.workflow_status == "TECHNICAL_FAILED":
        stage = (fact.workflow_stage or "").lower()
        error = (fact.workflow_error_code or "").upper()
        if (
            "lance" in stage
            or stage == "episode_commit"
            or any(token in error for token in ("LANCE", "CATALOG", "DATASET_WRITER"))
        ):
            return TaskPackageMainState.LANCE_FAILED
        if "align" in stage or fact.qc_status == "PASS":
            return TaskPackageMainState.ALIGNMENT_FAILED
        return TaskPackageMainState.VALIDATION_FAILED
    if fact.alignment_status == "ABORTED":
        return TaskPackageMainState.ALIGNMENT_FAILED
    if fact.alignment_status == "WRITING":
        return TaskPackageMainState.ALIGNING
    if fact.alignment_status == "READY":
        return TaskPackageMainState.LANCE_WRITING
    if fact.workflow_stage == "awaiting_slice":
        return TaskPackageMainState.AWAITING_SLICE
    if fact.qc_status == "PASS":
        return TaskPackageMainState.STANDARDIZATION_WAITING
    if fact.workflow_stage == "dispatch" and fact.workflow_error_code:
        return TaskPackageMainState.VALIDATION_FAILED
    if fact.verification_status == "REJECTED":
        return TaskPackageMainState.VALIDATION_FAILED
    if (
        fact.raw_committed
        and fact.qc_status is None
        and (
            (
                fact.workflow_status == "RUNNING"
                and fact.workflow_stage
                in {
                    "manifest",
                    "verification",
                    "qc",
                }
            )
            or (
                fact.source_episode_status == "PROCESSING"
                and fact.source_processing_status in {"RUNNING", "PROCESSING"}
            )
        )
    ):
        return TaskPackageMainState.VALIDATION_RUNNING
    if fact.verification_status == "RAW_VERIFIED":
        return TaskPackageMainState.QC_WAITING
    if fact.raw_committed:
        if fact.workflow_status == "RUNNING" and fact.workflow_stage in {
            "manifest",
            "verification",
        }:
            return TaskPackageMainState.VALIDATION_RUNNING
        return TaskPackageMainState.RAW_RECEIVED
    state = fact.upload_status or fact.rollout_status
    return {
        "UPLOADING": TaskPackageMainState.UPLOADING,
        "PAUSED": TaskPackageMainState.UPLOAD_PAUSED,
        "FAILED": TaskPackageMainState.UPLOAD_FAILED,
        "CANCELLED": TaskPackageMainState.CANCELLED,
        "MULTIPART_COMPLETED": TaskPackageMainState.RAW_COMMIT_PENDING,
    }.get(state, TaskPackageMainState.REGISTERED)


def _task_attainment(task: TaskStatusListItem) -> TaskAttainment:
    target = task.target
    if target is None:
        return TaskAttainment.NOT_CONFIGURED
    progress: list[int] = []
    if target.package_count is not None:
        progress.append(
            1
            if task.received_count > target.package_count
            else 0
            if task.received_count == target.package_count
            else -1
        )
    if target.duration_seconds is not None:
        duration = task.device_progress.confirmed_duration_seconds
        progress.append(
            1
            if duration > target.duration_seconds
            else 0
            if duration == target.duration_seconds
            else -1
        )
    if not progress:
        return TaskAttainment.UNKNOWN
    if any(value < 0 for value in progress):
        return TaskAttainment.IN_PROGRESS
    return (
        TaskAttainment.EXCEEDED if any(value > 0 for value in progress) else TaskAttainment.ATTAINED
    )


def _increment(
    counts: dict[TaskProcessingStage, dict[str, int]],
    stage: TaskProcessingStage,
    bucket: str,
) -> None:
    counts[stage][bucket] += 1


def _discarded(fact: TaskStatusPackageFact) -> bool:
    return is_discarded(fact.resolution_status, fact.source_episode_status)


def _closed(fact: TaskStatusPackageFact) -> bool:
    return _discarded(fact) or fact.duplicate_of_rollout_id is not None


def _stage_counts(packages: tuple[TaskStatusPackageFact, ...]) -> tuple[TaskStageCounts, ...]:
    buckets = (
        "not_started",
        "waiting",
        "running",
        "succeeded",
        "risk",
        "isolated",
        "cancelled",
        "blocked",
        "failed",
        "unavailable",
    )
    counts = {stage: {bucket: 0 for bucket in buckets} for stage in TASK_PROCESSING_STAGES}
    for fact in packages:
        if _closed(fact):
            # Receipt totals are historical; closed records have no downstream work.
            _increment(counts, TaskProcessingStage.TASK_EXECUTION, "succeeded")
            if fact.raw_committed:
                _increment(counts, TaskProcessingStage.PACKAGE_UPLOAD, "succeeded")
                _increment(counts, TaskProcessingStage.RAW_RECEIPT, "succeeded")
            else:
                _increment(counts, TaskProcessingStage.PACKAGE_UPLOAD, "isolated")
                _increment(counts, TaskProcessingStage.RAW_RECEIPT, "isolated")
            for stage in TASK_PROCESSING_STAGES[3:]:
                _increment(counts, stage, "isolated")
            continue
        main = _package_main_state(fact)
        duplicate = fact.duplicate_of_rollout_id is not None
        downstream_isolated = (
            duplicate
            or _is_reprocessing_conflict(fact)
            or fact.qc_status in {"RISK", "REJECT"}
            or fact.resolution_status == "DISCARDED"
        )
        _increment(counts, TaskProcessingStage.TASK_EXECUTION, "succeeded")
        if fact.raw_committed:
            _increment(counts, TaskProcessingStage.PACKAGE_UPLOAD, "succeeded")
            _increment(counts, TaskProcessingStage.RAW_RECEIPT, "succeeded")
        elif main is TaskPackageMainState.RAW_COMMIT_PENDING:
            _increment(counts, TaskProcessingStage.PACKAGE_UPLOAD, "succeeded")
            _increment(counts, TaskProcessingStage.RAW_RECEIPT, "waiting")
        else:
            upload_bucket = (
                "failed"
                if main is TaskPackageMainState.UPLOAD_FAILED
                else "cancelled"
                if main is TaskPackageMainState.CANCELLED
                else "blocked"
                if main is TaskPackageMainState.UPLOAD_PAUSED
                else "running"
                if main is TaskPackageMainState.UPLOADING
                else "waiting"
            )
            _increment(counts, TaskProcessingStage.PACKAGE_UPLOAD, upload_bucket)
            _increment(counts, TaskProcessingStage.RAW_RECEIPT, "not_started")

        if fact.episode_facts:
            # A recording can have slices in different queues. Count the package
            # once per stage, using actual slice work; completion requires all
            # active slices. An unsubmitted sibling must not hide a submitted one.
            episode_stages = [_stage_counts((episode,)) for episode in fact.episode_facts]
            for index, stage in enumerate(TASK_PROCESSING_STAGES[3:], start=3):
                members = [stages[index] for stages in episode_stages]
                # A submitted slice is an actionable review even when a sibling
                # has been returned. Keep the package in the same review queue.
                priority = (
                    ("waiting", "blocked", "failed", "unavailable", "running")
                    if stage is TaskProcessingStage.REVIEW
                    else ("failed", "blocked", "unavailable", "running", "waiting")
                )
                bucket = next(
                    (
                        candidate
                        for candidate in (*priority, "risk", "not_started", "isolated")
                        if any(getattr(member, candidate) for member in members)
                    ),
                    "succeeded",
                )
                _increment(counts, stage, bucket)
            continue

        if fact.duplicate_of_rollout_id is not None:
            validation_bucket = "isolated"
        elif not fact.raw_committed or (
            main is TaskPackageMainState.AWAITING_SLICE and fact.qc_status is None
        ):
            validation_bucket = "not_started"
        elif (
            fact.verification_status == "REJECTED" or main is TaskPackageMainState.VALIDATION_FAILED
        ):
            validation_bucket = "failed"
        elif fact.qc_status in {"RISK", "REJECT"}:
            validation_bucket = "isolated"
        elif fact.qc_status == "PASS":
            validation_bucket = "succeeded"
        elif main is TaskPackageMainState.VALIDATION_RUNNING:
            validation_bucket = "running"
        else:
            validation_bucket = "waiting"
        _increment(counts, TaskProcessingStage.AUTOMATIC_VALIDATION, validation_bucket)

        if downstream_isolated:
            standard_bucket = "isolated"
        elif not fact.technical_state_available and fact.qc_status == "PASS":
            standard_bucket = "unavailable"
        elif main is TaskPackageMainState.PROCESSING_RESUME_REQUIRED:
            standard_bucket = "blocked"
        elif main in {TaskPackageMainState.ALIGNMENT_FAILED, TaskPackageMainState.LANCE_FAILED}:
            standard_bucket = "failed"
        elif main in {TaskPackageMainState.ALIGNING, TaskPackageMainState.LANCE_WRITING}:
            standard_bucket = "running"
        elif fact.lance_ready:
            standard_bucket = "succeeded"
        elif fact.qc_status != "PASS":
            standard_bucket = "not_started"
        else:
            standard_bucket = "waiting"
        _increment(counts, TaskProcessingStage.STANDARDIZATION, standard_bucket)

        if downstream_isolated:
            annotation_bucket = "isolated"
        elif not fact.lance_ready:
            annotation_bucket = "not_started"
        elif fact.annotation_task_id is None:
            annotation_bucket = "waiting"
        elif fact.annotation_status == "APPROVED" or fact.annotation_status == "SUBMITTED":
            annotation_bucket = "succeeded"
        else:
            annotation_bucket = "running"
        _increment(counts, TaskProcessingStage.ANNOTATION, annotation_bucket)
        if downstream_isolated:
            review_bucket = "isolated"
        elif not fact.lance_ready or fact.annotation_task_id is None:
            review_bucket = "not_started"
        elif fact.annotation_status == "SUBMITTED":
            review_bucket = "waiting"
        elif fact.annotation_status == "APPROVED":
            review_bucket = "succeeded"
        elif fact.annotation_status in {"NEEDS_REVISION", "REJECTED"}:
            review_bucket = "blocked"
        else:
            review_bucket = "not_started"
        _increment(counts, TaskProcessingStage.REVIEW, review_bucket)
        publication_bucket = (
            "isolated"
            if downstream_isolated
            else "succeeded"
            if fact.published
            else "waiting"
            if fact.lance_ready and fact.annotation_status == "APPROVED"
            else "not_started"
        )
        _increment(counts, TaskProcessingStage.PUBLICATION, publication_bucket)
    return tuple(TaskStageCounts(stage=stage, **counts[stage]) for stage in TASK_PROCESSING_STAGES)


def _qc_counts(
    packages: tuple[TaskStatusPackageFact, ...],
    unavailable_sources: tuple[str, ...],
) -> TaskQcCounts:
    received = tuple(item for item in packages if item.raw_committed and not _discarded(item))
    canonical = tuple(item for item in received if item.duplicate_of_rollout_id is None)
    qc_eligible = tuple(item for item in canonical if item.verification_status == "RAW_VERIFIED")
    return TaskQcCounts(
        awaiting_slice=sum(
            _package_main_state(item) is TaskPackageMainState.AWAITING_SLICE for item in canonical
        ),
        waiting=next(
            stage.waiting
            for stage in _stage_counts(packages)
            if stage.stage is TaskProcessingStage.AUTOMATIC_VALIDATION
        ),
        passed=sum(item.qc_status == "PASS" for item in canonical),
        risk=sum(item.qc_status == "RISK" for item in canonical),
        rejected=sum(item.qc_status == "REJECT" for item in canonical),
        duplicate=sum(item.duplicate_of_rollout_id is not None for item in received),
        reprocessing_conflicts=sum(_is_reprocessing_conflict(item) for item in packages),
        discarded=sum(_discarded(item) for item in packages),
        unavailable=(len(qc_eligible) if "quality_rollout_summaries" in unavailable_sources else 0),
    )


def _task_pipeline_status(
    facts: TaskStatusProjectionFacts,
    *,
    task_count: int,
) -> TaskPipelineStatus:
    return TaskPipelineStatus(
        task_count=task_count,
        package_count=len(facts.packages),
        qc=_qc_counts(facts.packages, facts.unavailable_sources),
        stages=_stage_counts(facts.packages),
        issues=_data_issues(facts.packages),
        unavailable_sources=facts.unavailable_sources,
    )


def _blockers(
    packages: tuple[TaskStatusPackageFact, ...], task_id: str
) -> tuple[TaskStatusBlocker, ...]:
    grouped: dict[tuple[str, str, str, bool], int] = {}
    for fact in packages:
        if _closed(fact) or fact.resolution_status in {"PENDING", "RUNNING", "FAILED"}:
            continue
        if fact.duplicate_of_rollout_id is not None:
            continue
        main = _package_main_state(fact)
        value: tuple[str, str, str, bool] | None = None
        from hc_data_platform.quality.processing_errors import PROCESSING_ERRORS

        code = fact.workflow_error_code or fact.verification_reason_code
        if code == MCAP_ASSET_CONFLICT:
            value = (code, "录制登记失败", "TECHNICAL", True)
        elif fact.raw_problem and main is TaskPackageMainState.VALIDATION_FAILED:
            raw = fact.raw_problem
            value = (raw.code, raw.label, "RAW_VALIDATION", raw.code == "RECORDING_WORKER_SHUTDOWN")
        elif code in PROCESSING_ERRORS:
            value = (code, PROCESSING_ERRORS[code], "RAW_VALIDATION", False)
        elif main is TaskPackageMainState.UPLOAD_FAILED:
            value = (fact.upload_failure_code or "UPLOAD_FAILED", "上传失败", "UPLOAD", True)
        elif main is TaskPackageMainState.VALIDATION_FAILED:
            value = (
                fact.verification_reason_code or "RAW_STRUCTURE_REJECTED",
                "采集通道与数据集结构不匹配"
                if fact.workflow_error_code == "RECORDING_DATASET_SCHEMA_MISMATCH"
                else "处理配置不完整"
                if fact.workflow_stage == "dispatch"
                else "原始数据校验未通过",
                "RAW_VALIDATION",
                False,
            )
        elif main is TaskPackageMainState.ALIGNMENT_FAILED:
            value = (
                fact.workflow_error_code or "ALIGNMENT_TECHNICAL_FAILED",
                "时间对齐失败",
                "TECHNICAL",
                True,
            )
        elif main is TaskPackageMainState.LANCE_FAILED:
            value = (
                fact.workflow_error_code or "LANCE_WRITE_FAILED",
                "数据集登记失败"
                if fact.workflow_error_code == "DATASET_INGEST_PROJECTION_CONFLICT"
                else "入库提交失败"
                if fact.workflow_stage == "episode_commit"
                else "Lance写入技术失败",
                "TECHNICAL",
                True,
            )
        elif main is TaskPackageMainState.PROCESSING_RESUME_REQUIRED:
            value = ("PROCESSING_RESUME_REQUIRED", "质检已通过，待继续处理", "TECHNICAL", True)
        if value is not None:
            grouped[value] = grouped.get(value, 0) + 1
    task_query = quote(task_id, safe="")
    links = {
        "UPLOAD": f"/ingest/uploads/records?task_id={task_query}&status=FAILED",
        "RAW_VALIDATION": f"/ingest/uploads/records?task_id={task_query}",
        "QUALITY": f"/ingest/uploads/records?task_id={task_query}",
        "TECHNICAL": f"/ingest/uploads/records?task_id={task_query}",
        "REVIEW": "/annotations/tag-review",
    }
    return tuple(
        TaskStatusBlocker(
            reason_code=code,
            label=label,
            category=cast(
                Literal["UPLOAD", "RAW_VALIDATION", "QUALITY", "TECHNICAL", "REVIEW"],
                category,
            ),
            count=count,
            retryable=retryable,
            deep_link=links[category],
        )
        for (code, label, category, retryable), count in sorted(
            grouped.items(), key=lambda item: (-item[1], item[0][0])
        )
    )


def _data_issues(packages: tuple[TaskStatusPackageFact, ...]) -> tuple[TaskDataIssue, ...]:
    issues: list[TaskDataIssue] = []
    for fact in packages:
        if _closed(fact):
            continue
        category: Literal[
            "DUPLICATE", "QUALITY", "TECHNICAL", "PROCESSING_CONFLICT", "RESUME_REQUIRED"
        ]
        stage = TaskProcessingStage.AUTOMATIC_VALIDATION
        if _is_reprocessing_conflict(fact):
            category, code, label = (
                "PROCESSING_CONFLICT",
                "ALIGNMENT_ATTEMPT_IMMUTABLE",
                "处理结果冲突",
            )
            stage = TaskProcessingStage.STANDARDIZATION
            description = (
                "同一原始数据已有对齐结果，本次重复处理生成的结果与历史结果不一致，"
                "为保护历史数据已停止写入。此数据包尚未入库，需核对处理版本后重新处理。"
            )
        elif _processing_interruption(fact) == "RESUME_REQUIRED":
            category, code, label = (
                "RESUME_REQUIRED",
                "PROCESSING_RESUME_REQUIRED",
                "质检已通过，待继续处理",
            )
            stage = TaskProcessingStage.STANDARDIZATION
            description = (
                "此前处理已停止，当前质检结果已通过，但尚未完成标准化入库。"
                "质检结果更新不会自动恢复已停止的任务，请重试未完成处理。"
            )
        elif fact.raw_committed and fact.qc_status in {"RISK", "REJECT"}:
            category, code = "QUALITY", f"QC_{fact.qc_status}"
            label = "质量风险" if fact.qc_status == "RISK" else "质检拒绝"
            description = "此数据包未通过自动质检，已暂停后续处理，可查看检测结果和原始数据。"
        else:
            blockers = _blockers((fact,), fact.task_id)
            if not blockers:
                continue
            blocker = blockers[0]
            category, code, label = "TECHNICAL", blocker.reason_code, blocker.label
            stage = {
                "UPLOAD": TaskProcessingStage.PACKAGE_UPLOAD,
                "RAW_VALIDATION": TaskProcessingStage.AUTOMATIC_VALIDATION,
                "TECHNICAL": TaskProcessingStage.STANDARDIZATION,
            }[blocker.category]
            description = f"此数据包在{label}处停止，请核对原始数据及错误码。"
            if fact.raw_problem and code == fact.raw_problem.code:
                description = fact.raw_problem.description
            elif blocker.category == "RAW_VALIDATION":
                description = f"{label}。本次记录未提供具体的话题或字段。"
            if code == MCAP_ASSET_CONFLICT:
                stage = TaskProcessingStage.AUTOMATIC_VALIDATION
                description = "新录制登记文件时与已有录制的存储路径冲突，质检尚未开始。请重试处理，无需重新上传。"
        issues.append(
            TaskDataIssue(
                task_id=fact.task_id,
                rollout_id=fact.rollout_id,
                data_package_id=fact.data_package_id,
                category=category,
                stage=stage,
                reason_code=code,
                label=label,
                description=description,
                duplicate_of_rollout_id=fact.duplicate_of_rollout_id,
                source_episode_index=fact.source_episode_index,
                source_import_id=fact.source_import_id,
                source_file_name=fact.source_file_name,
                recording_id=fact.recording_id,
                qc_status=fact.qc_status,
                lance_ready=fact.lance_ready,
                alignment_attempt_id=fact.alignment_attempt_id,
                findings=tuple(
                    finding
                    for finding in fact.quality_findings
                    if finding.severity.upper() not in {"INFO", "PASS"}
                )
                if category == "QUALITY"
                else (),
            )
        )
    return tuple(issues)


def _actions(
    task: TaskStatusListItem,
    blockers: tuple[TaskStatusBlocker, ...],
    packages: tuple[TaskStatusPackageFact, ...],
    attainment: TaskAttainment,
) -> tuple[TaskStatusAction, ...]:
    task_query = quote(task.task_id, safe="")
    packages = tuple(item for item in packages if not _closed(item))
    actions: list[TaskStatusAction] = []
    categories = {item.category for item in blockers}
    quality_problem_count = sum(
        item.duplicate_of_rollout_id is not None
        or _is_reprocessing_conflict(item)
        or item.qc_status in {"RISK", "REJECT"}
        for item in packages
    )
    if "UPLOAD" in categories:
        actions.append(
            TaskStatusAction(
                action="VIEW_UPLOAD_FAILURES",
                label="查看上传失败",
                deep_link=f"/ingest/uploads/records?task_id={task_query}&status=FAILED",
            )
        )
    if "RAW_VALIDATION" in categories:
        actions.append(
            TaskStatusAction(
                action="VIEW_RAW_DIAGNOSTICS",
                label="查看Raw诊断",
                deep_link=f"/ingest/uploads/records?task_id={task_query}",
            )
        )
    if quality_problem_count:
        actions.append(
            TaskStatusAction(
                action="VIEW_QC_ANOMALIES",
                label="查看问题数据",
                deep_link="/manual/issues?source=AUTO_QC",
            )
        )
    if any(item.category == "TECHNICAL" and item.retryable for item in blockers):
        actions.append(
            TaskStatusAction(
                action="RETRY_TECHNICAL_PROCESSING",
                label="重试技术处理",
                deep_link=f"/ingest/uploads/records?task_id={task_query}",
            )
        )
    annotation_packages = tuple(
        episode
        for package in packages
        for episode in (package.episode_facts or (package,))
        if not _closed(episode) and episode.lance_ready
    )
    annotation = next(
        (
            item.annotation_task_id
            for item in annotation_packages
            if item.annotation_task_id and item.annotation_status != "APPROVED"
        ),
        None,
    )
    if annotation is not None:
        actions.append(
            TaskStatusAction(
                action="ENTER_ANNOTATION",
                label="进入标注",
                deep_link=f"/annotations/tasks/{quote(annotation, safe='')}",
            )
        )
    if any(item.annotation_status == "SUBMITTED" for item in annotation_packages):
        actions.append(
            TaskStatusAction(
                action="VIEW_PENDING_REVIEW",
                label="查看待审核",
                deep_link="/annotations/tag-review",
            )
        )
    if (
        attainment in {TaskAttainment.ATTAINED, TaskAttainment.EXCEEDED}
        and task.lifecycle is TaskLifecycle.ACTIVE
    ):
        actions.append(
            TaskStatusAction(
                action="CLOSE_TASK",
                label="查看任务并关闭",
                deep_link=f"/collection-tasks?task_id={task_query}",
            )
        )
    if not actions:
        actions.append(
            TaskStatusAction(
                action="VIEW_TASK",
                label="查看采集任务",
                deep_link=f"/collection-tasks?task_id={task_query}",
            )
        )
    return tuple(actions[:3])


def _selected_task_status(
    task: TaskStatusListItem,
    facts: TaskStatusProjectionFacts,
) -> SelectedTaskStatus:
    packages = tuple(item for item in facts.packages if item.task_id == task.task_id)
    canonical_packages = tuple(item for item in packages if not _closed(item))
    main_counts: dict[TaskPackageMainState, int] = {}
    for fact in packages:
        state = _package_main_state(fact)
        main_counts[state] = main_counts.get(state, 0) + 1
    qc = _qc_counts(packages, facts.unavailable_sources)
    standardization = TaskStandardizationCounts(
        resume_required=sum(
            _package_main_state(item) is TaskPackageMainState.PROCESSING_RESUME_REQUIRED
            for item in canonical_packages
        ),
        waiting=sum(
            _package_main_state(item) is TaskPackageMainState.STANDARDIZATION_WAITING
            for item in canonical_packages
        ),
        aligning=sum(
            _package_main_state(item) is TaskPackageMainState.ALIGNING
            for item in canonical_packages
        ),
        alignment_failed=sum(
            _package_main_state(item) is TaskPackageMainState.ALIGNMENT_FAILED
            for item in canonical_packages
        ),
        lance_writing=sum(
            _package_main_state(item) is TaskPackageMainState.LANCE_WRITING
            for item in canonical_packages
        ),
        lance_failed=sum(
            _package_main_state(item) is TaskPackageMainState.LANCE_FAILED
            for item in canonical_packages
        ),
        ready=sum(item.lance_ready for item in canonical_packages),
        isolated_by_quality=sum(
            item.qc_status in {"RISK", "REJECT"} for item in canonical_packages
        ),
        unavailable=len(canonical_packages)
        if any(
            source in facts.unavailable_sources
            for source in (
                "aligned_fragment_attempts",
                "lance_rollout_lineage",
                "workflow_execution_state",
            )
        )
        else 0,
    )
    blockers = _blockers(packages, task.task_id)
    attainment = _task_attainment(task)
    stages = _stage_counts(packages)
    problem_stages = {item.stage for item in _data_issues(packages)}
    active = next(
        (
            item.stage
            for item in stages
            if item.waiting
            or item.running
            or item.blocked
            or item.failed
            or item.unavailable
            or item.stage in problem_stages
            or (item.stage is TaskProcessingStage.AUTOMATIC_VALIDATION and qc.awaiting_slice)
        ),
        None,
    )
    active_stage = active or next(
        (item.stage for item in reversed(stages) if item.succeeded),
        TaskProcessingStage.TASK_EXECUTION,
    )
    labels = {
        TaskProcessingStage.TASK_EXECUTION: "任务执行",
        TaskProcessingStage.PACKAGE_UPLOAD: "数据包登记与上传",
        TaskProcessingStage.RAW_RECEIPT: "Raw接收",
        TaskProcessingStage.AUTOMATIC_VALIDATION: "自动校验",
        TaskProcessingStage.STANDARDIZATION: "标准化入库",
        TaskProcessingStage.ANNOTATION: "标注",
        TaskProcessingStage.REVIEW: "审核",
        TaskProcessingStage.PUBLICATION: "发布",
    }
    next_step = (
        blockers[0].label
        if blockers
        else "录制已通过质检，请确认切片区间并提交成片，提交后自动对齐入库。"
        if active_stage is TaskProcessingStage.AUTOMATIC_VALIDATION and qc.awaiting_slice
        else (
            "任务已达标，生命周期仍为ACTIVE，请确认后关闭任务。"
            if attainment in {TaskAttainment.ATTAINED, TaskAttainment.EXCEEDED}
            and task.lifecycle is TaskLifecycle.ACTIVE
            else "当前没有待处理项。"
            if active is None
            else f"继续处理“{labels[active_stage]}”阶段的数据。"
        )
    )
    return SelectedTaskStatus(
        task=task,
        attainment=attainment,
        current_stage=active_stage,
        current_stage_label=labels[active_stage],
        next_step=next_step,
        qc=qc,
        standardization=standardization,
        stages=stages,
        main_state_counts=main_counts,
        blocker_count=sum(item.count for item in blockers),
        blockers=blockers,
        actions=_actions(task, blockers, packages, attainment),
        unavailable_sources=facts.unavailable_sources,
    )
