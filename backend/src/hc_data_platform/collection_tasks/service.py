from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID, uuid5

from hc_data_platform.capture_schemes.references import SetTaskPlan
from hc_data_platform.core.context import current_request_context
from hc_data_platform.core.errors import problem
from hc_data_platform.core.pagination import CursorCodec
from hc_data_platform.security.idempotency import (
    IdempotencyStore,
    InMemoryIdempotencyStore,
    request_fingerprint,
)
from hc_data_platform.security.versioning import ResourceVersion

from .models import (
    BatchCollectionTaskProgressResponse,
    CollectionTaskAcceptancePolicy,
    CollectionTaskAcceptanceSummary,
    CollectionTaskAttainment,
    CollectionTaskAttainmentStatus,
    CollectionTaskPackage,
    CollectionTaskPackageList,
    CollectionTaskPage,
    CollectionTaskProgress,
    CollectionTaskQcProgress,
    CollectionTaskQualityRequirementStatus,
    CollectionTaskRatio,
    CollectionTaskRecord,
    CollectionTaskStatus,
    CollectionTaskTargetMetric,
    CollectionTaskTargetMetricStatus,
    CreateCollectionTask,
    ManifestObservedSources,
    ProgressFacts,
    UpdateCollectionTask,
    dataset_id_for_collection_task,
    utc_now,
)
from .repository import InMemoryCollectionTaskRepository, task_not_found

_TASK_ID_NAMESPACE = UUID("e076395c-8aa8-44cd-87e0-10e9b25a910d")
_CURSOR_VERSION = 1


class CollectionTaskRepositoryPort(Protocol):
    def is_dataset_assignable(
        self, organization_id: str, project_id: str, dataset_id: str
    ) -> bool: ...

    def dataset_scene_fingerprints(
        self,
        organization_id: str,
        project_id: str,
        dataset_id: str,
        *,
        exclude_task_id: str | None = None,
    ) -> tuple[str, ...]: ...

    def has_received_packages(
        self, organization_id: str, project_id: str, collection_task_id: str
    ) -> bool: ...

    def create(
        self, task: CollectionTaskRecord, *, capture_plan: SetTaskPlan | None = None
    ) -> CollectionTaskRecord: ...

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
    ) -> tuple[tuple[CollectionTaskRecord, ...], bool]: ...

    def get(
        self,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
    ) -> CollectionTaskRecord | None: ...

    def update(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
        changes: dict[str, object],
    ) -> CollectionTaskRecord: ...

    def close(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
    ) -> CollectionTaskRecord: ...

    def cancel(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
    ) -> CollectionTaskRecord: ...

    def reopen(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        expected_version: int,
    ) -> CollectionTaskRecord: ...

    def captures(
        self, organization_id: str, project_id: str, region_code: str, task_id: str | None = None
    ) -> tuple: ...

    def progress(
        self,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        region_code: str,
    ) -> ProgressFacts: ...

    def batch_progress(
        self,
        organization_id: str,
        project_id: str,
        collection_task_ids: tuple[str, ...],
        region_code: str,
    ) -> dict[str, tuple[CollectionTaskRecord, ProgressFacts]]: ...

    def packages(
        self,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        region_code: str,
        assigned_dataset_id: str,
    ) -> tuple[CollectionTaskPackage, ...]: ...


@dataclass(frozen=True, slots=True)
class CommandResult:
    record: CollectionTaskRecord
    replayed: bool


class CollectionTaskService:
    def __init__(
        self,
        repository: CollectionTaskRepositoryPort | None = None,
        idempotency: IdempotencyStore | None = None,
        *,
        cursor_secret: str = "collection-task-local-cursor-secret",
        deletion=None,
    ) -> None:
        self.repository = repository or InMemoryCollectionTaskRepository()
        self.idempotency = idempotency or InMemoryIdempotencyStore()
        self._cursor = CursorCodec(cursor_secret)
        self.deletion = deletion

    @staticmethod
    def etag(record: CollectionTaskRecord) -> str:
        return ResourceVersion(record.version).etag

    def create(
        self,
        *,
        organization_id: str,
        project_id: str,
        command: CreateCollectionTask,
        idempotency_key: str,
        created_by: str | None = None,
    ) -> CommandResult:
        # Preserve pre-upgrade create fingerprints when the new optional field is absent.
        payload = command.model_dump(
            mode="json", exclude={"capture_plan"} if command.capture_plan is None else set()
        )
        if command.capture_plan is not None:
            payload["capture_region_code"] = current_request_context().region_code
        if not command.collection_description:
            payload.pop("collection_description")
        if not command.upload_day_notes:
            payload.pop("upload_day_notes")
        if command.governance is None:
            payload.pop("governance", None)
        if not command.model_instruction_zh:
            payload.pop("model_instruction_zh", None)
        if not command.model_instruction_en:
            payload.pop("model_instruction_en", None)
        if not command.qc_criteria:
            payload.pop("qc_criteria", None)
        if command.parent_task_spec_id is None:
            payload.pop("parent_task_spec_id", None)
        fingerprint = request_fingerprint(payload)
        task_id = str(
            uuid5(_TASK_ID_NAMESPACE, f"{organization_id}\0{project_id}\0{idempotency_key}")
        )

        def create_once() -> CollectionTaskRecord:
            dataset_id = command.dataset_id or dataset_id_for_collection_task(
                organization_id,
                project_id,
                task_id,
            )
            if command.dataset_id is not None and not self.repository.is_dataset_assignable(
                organization_id,
                project_id,
                command.dataset_id,
            ):
                raise problem(
                    status=422,
                    code="COLLECTION_TASK_DATASET_NOT_ASSIGNABLE",
                    title="Dataset cannot receive this task",
                    detail=(
                        "Select an active dataset in the current organization and project, "
                        "or let the task create a new dataset."
                    ),
                )
            if command.dataset_id is not None:
                self._validate_dataset_scene_fingerprint(
                    organization_id=organization_id,
                    project_id=project_id,
                    dataset_id=command.dataset_id,
                    scene_fingerprint=(
                        command.target.scene_fingerprint if command.target is not None else None
                    ),
                    exclude_task_id=task_id,
                )
            if command.parent_task_spec_id is not None:
                self._validate_parent_task(
                    organization_id=organization_id,
                    project_id=project_id,
                    collection_task_id=task_id,
                    parent_task_spec_id=command.parent_task_spec_id,
                )
            return self.repository.create(
                CollectionTaskRecord(
                    collection_task_id=task_id,
                    organization_id=organization_id,
                    project_id=project_id,
                    dataset_id=dataset_id,
                    created_by=created_by,
                    name=command.name,
                    type=command.type,
                    collection_description=command.collection_description,
                    upload_day_notes=command.upload_day_notes,
                    scenario=command.scenario,
                    description=command.description,
                    model_instruction_zh=command.model_instruction_zh,
                    model_instruction_en=command.model_instruction_en,
                    qc_criteria=command.qc_criteria,
                    parent_task_spec_id=command.parent_task_spec_id,
                    target=command.target,
                    quality_threshold=command.quality_threshold,
                    governance=command.governance,
                    create_fingerprint=fingerprint,
                ),
                capture_plan=command.capture_plan,
            )

        result = self.idempotency.execute(
            scope=project_id,
            key=f"collection-task:{organization_id}:create:{idempotency_key}",
            payload=payload,
            action=create_once,
        )
        return CommandResult(record=result.value, replayed=result.replayed)

    def list(
        self,
        *,
        organization_id: str,
        project_id: str,
        status: CollectionTaskStatus | None,
        limit: int,
        cursor: str | None,
        q: str | None = None,
        notes: str | None = None,
    ) -> CollectionTaskPage:
        normalized_q = q.strip() if q and q.strip() else None
        normalized_notes = notes.strip() if notes and notes.strip() else None
        after = self._decode_cursor(
            cursor,
            organization_id=organization_id,
            project_id=project_id,
            status=status,
            q=normalized_q,
            notes=normalized_notes,
        )
        records, has_more = self.repository.list(
            organization_id=organization_id,
            project_id=project_id,
            status=status,
            limit=limit,
            after=after,
            q=normalized_q,
            notes=normalized_notes,
        )
        next_cursor = None
        if has_more and records:
            last = records[-1]
            cursor_payload: dict[str, object] = {
                "v": _CURSOR_VERSION,
                "organization_id": organization_id,
                "project_id": project_id,
                "status": None if status is None else status.value,
                "created_at": last.created_at.isoformat(),
                "collection_task_id": last.collection_task_id,
            }
            if normalized_q is not None:
                cursor_payload["q"] = normalized_q
            if normalized_notes is not None:
                cursor_payload["notes"] = normalized_notes
            next_cursor = self._cursor.encode(cursor_payload)
        return CollectionTaskPage(
            items=tuple(record.public() for record in records),
            next_cursor=next_cursor,
        )

    def detail(
        self,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
    ) -> CollectionTaskRecord:
        record = self.repository.get(organization_id, project_id, collection_task_id)
        if record is None:
            raise task_not_found()
        return record

    def update(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        command: UpdateCollectionTask,
        if_match: str,
    ) -> CollectionTaskRecord:
        changes = command.model_dump(exclude_unset=True)
        if not changes:
            raise problem(
                status=422,
                code="COLLECTION_TASK_UPDATE_EMPTY",
                title="Collection task update is empty",
                detail="At least one editable task field must be supplied.",
            )
        current = self.detail(organization_id, project_id, collection_task_id)
        requested_dataset_id = changes.get("dataset_id")
        if isinstance(requested_dataset_id, str) and requested_dataset_id != current.dataset_id:
            if not self.repository.is_dataset_assignable(
                organization_id,
                project_id,
                requested_dataset_id,
            ):
                raise problem(
                    status=422,
                    code="COLLECTION_TASK_DATASET_NOT_ASSIGNABLE",
                    title="Dataset cannot receive this task",
                    detail=("Select an active dataset in the current organization and project."),
                )
            if self.repository.has_received_packages(
                organization_id,
                project_id,
                collection_task_id,
            ):
                raise problem(
                    status=409,
                    code="COLLECTION_TASK_DATASET_REASSIGNMENT_BLOCKED",
                    title="Dataset assignment is locked",
                    detail=(
                        "This task already has received data. Use an explicit data migration "
                        "or split workflow instead of changing its dataset."
                    ),
                )
        if "parent_task_spec_id" in changes and changes["parent_task_spec_id"] is not None:
            self._validate_parent_task(
                organization_id=organization_id,
                project_id=project_id,
                collection_task_id=collection_task_id,
                parent_task_spec_id=str(changes["parent_task_spec_id"]),
            )
        effective_dataset_id = (
            requested_dataset_id
            if isinstance(requested_dataset_id, str)
            else current.dataset_id
        )
        effective_fp = (
            (command.target.scene_fingerprint if command.target is not None else None)
            if "target" in changes
            else (current.target.scene_fingerprint if current.target is not None else None)
        )
        if effective_dataset_id and effective_fp and (
            effective_dataset_id != current.dataset_id or "target" in changes
        ):
            self._validate_dataset_scene_fingerprint(
                organization_id=organization_id,
                project_id=project_id,
                dataset_id=effective_dataset_id,
                scene_fingerprint=effective_fp,
                exclude_task_id=collection_task_id,
            )
        expected_version = ResourceVersion.from_etag(if_match).value
        return self.repository.update(
            organization_id=organization_id,
            project_id=project_id,
            collection_task_id=collection_task_id,
            expected_version=expected_version,
            changes=changes,
        )

    def _validate_dataset_scene_fingerprint(
        self,
        *,
        organization_id: str,
        project_id: str,
        dataset_id: str,
        scene_fingerprint: str | None,
        exclude_task_id: str | None = None,
    ) -> None:
        if not scene_fingerprint:
            return
        existing = self.repository.dataset_scene_fingerprints(
            organization_id,
            project_id,
            dataset_id,
            exclude_task_id=exclude_task_id,
        )
        conflicts = tuple(fp for fp in existing if fp != scene_fingerprint)
        if conflicts:
            existing_text = "、".join(conflicts)
            raise problem(
                status=409,
                code="COLLECTION_TASK_SCENE_FINGERPRINT_MISMATCH",
                title="Dataset scene fingerprint mismatch",
                detail=(
                    f"目标数据集已绑定不同标定指纹（{existing_text}），与当前任务的 "
                    f"scene_fingerprint（{scene_fingerprint}）不一致。换标定或调整桌面后请新建专属数据集。"
                ),
                details={
                    "dataset_id": dataset_id,
                    "requested_scene_fingerprint": scene_fingerprint,
                    "existing_scene_fingerprints": list(conflicts),
                },
            )

    def _validate_parent_task(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        parent_task_spec_id: str,
    ) -> None:
        if parent_task_spec_id == collection_task_id:
            raise problem(
                status=422,
                code="COLLECTION_TASK_INVALID_PARENT",
                title="Invalid parent task",
                detail="采集任务不能将自身设为父任务。",
            )
        visited: set[str] = {collection_task_id}
        cursor_id: str | None = parent_task_spec_id
        depth = 0
        while cursor_id is not None and depth < 32:
            if cursor_id in visited:
                raise problem(
                    status=422,
                    code="COLLECTION_TASK_PARENT_CYCLE",
                    title="Parent task cycle detected",
                    detail="检测到父子任务循环引用，请选择其他父任务。",
                )
            parent = self.repository.get(organization_id, project_id, cursor_id)
            if parent is None:
                if depth == 0:
                    raise problem(
                        status=422,
                        code="COLLECTION_TASK_PARENT_NOT_FOUND",
                        title="Parent task not found",
                        detail="指定的父任务不存在或不在当前项目中。",
                    )
                break
            visited.add(cursor_id)
            cursor_id = parent.parent_task_spec_id
            depth += 1

    def close(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        if_match: str,
        idempotency_key: str,
    ) -> CommandResult:
        expected_version = ResourceVersion.from_etag(if_match).value
        payload = {
            "collection_task_id": collection_task_id,
            "if_match": if_match,
        }

        def close_once() -> CollectionTaskRecord:
            return self.repository.close(
                organization_id=organization_id,
                project_id=project_id,
                collection_task_id=collection_task_id,
                expected_version=expected_version,
            )

        result = self.idempotency.execute(
            scope=project_id,
            key=(f"collection-task:{organization_id}:close:{collection_task_id}:{idempotency_key}"),
            payload=payload,
            action=close_once,
        )
        return CommandResult(record=result.value, replayed=result.replayed)

    def cancel(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        if_match: str,
        idempotency_key: str,
    ) -> CommandResult:
        return self._transition(
            organization_id=organization_id,
            project_id=project_id,
            collection_task_id=collection_task_id,
            if_match=if_match,
            idempotency_key=idempotency_key,
            action="cancel",
        )

    def reopen(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        if_match: str,
        idempotency_key: str,
    ) -> CommandResult:
        return self._transition(
            organization_id=organization_id,
            project_id=project_id,
            collection_task_id=collection_task_id,
            if_match=if_match,
            idempotency_key=idempotency_key,
            action="reopen",
        )

    def _transition(
        self,
        *,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        if_match: str,
        idempotency_key: str,
        action: str,
    ) -> CommandResult:
        expected_version = ResourceVersion.from_etag(if_match).value
        payload = {
            "collection_task_id": collection_task_id,
            "if_match": if_match,
            "action": action,
        }

        def transition_once() -> CollectionTaskRecord:
            if action == "cancel":
                return self.repository.cancel(
                    organization_id=organization_id,
                    project_id=project_id,
                    collection_task_id=collection_task_id,
                    expected_version=expected_version,
                )
            if action == "reopen":
                return self.repository.reopen(
                    organization_id=organization_id,
                    project_id=project_id,
                    collection_task_id=collection_task_id,
                    expected_version=expected_version,
                )
            raise ValueError(f"unsupported collection task transition action {action!r}")

        result = self.idempotency.execute(
            scope=project_id,
            key=(
                f"collection-task:{organization_id}:{action}:{collection_task_id}:{idempotency_key}"
            ),
            payload=payload,
            action=transition_once,
        )
        return CommandResult(record=result.value, replayed=result.replayed)

    def captures(
        self,
        organization_id,
        project_id,
        region_code,
        task_id=None,
        *,
        limit=20,
        offset=0,
        robot_id=None,
        dataset_id=None,
        unfinished_uploads_only=False,
    ):
        from .captures import CaptureProgressPage, capture_counts

        if task_id is not None:
            self.detail(organization_id, project_id, task_id)
        items = self.repository.captures(organization_id, project_id, region_code, task_id)
        if robot_id is not None:
            items = tuple(item for item in items if item.robot_id == robot_id)
        if dataset_id is not None:
            items = tuple(item for item in items if item.dataset_id == dataset_id)
        if unfinished_uploads_only:
            items = tuple(
                item
                for item in items
                if not item.received
                and item.upload_state in {"UPLOADING", "PAUSED", "READY_TO_COMMIT", "FAILED"}
            )
        return CaptureProgressPage(
            items=items[offset : offset + limit], total=len(items), counts=capture_counts(items)
        )

    def progress(
        self,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        region_code: str,
    ) -> CollectionTaskProgress:
        task = self.detail(organization_id, project_id, collection_task_id)
        facts = self.repository.progress(
            organization_id,
            project_id,
            collection_task_id,
            region_code,
        )
        return self._build_progress(task, facts)

    def batch_progress(
        self,
        organization_id: str,
        project_id: str,
        collection_task_ids: Sequence[str],
        region_code: str,
    ) -> BatchCollectionTaskProgressResponse:
        deduplicated = tuple(dict.fromkeys(collection_task_ids))
        if not deduplicated:
            return BatchCollectionTaskProgressResponse(items={})
        facts_by_task = self.repository.batch_progress(
            organization_id,
            project_id,
            deduplicated,
            region_code,
        )
        items = {
            task_id: self._build_progress(*facts_by_task[task_id])
            for task_id in deduplicated
            if task_id in facts_by_task
        }
        return BatchCollectionTaskProgressResponse(items=items)

    def _build_progress(
        self, task: CollectionTaskRecord, facts: ProgressFacts
    ) -> CollectionTaskProgress:
        evaluated = facts.evaluated_count
        if facts.pending_count < 0:
            raise RuntimeError("QC facts cannot exceed received package facts")
        return CollectionTaskProgress(
            collection_task_id=task.collection_task_id,
            organization_id=task.organization_id,
            project_id=task.project_id,
            status=task.status,
            as_of=facts.as_of,
            captures=facts.captures,
            received_package_count=facts.received_package_count,
            captured_duration_seconds=facts.captured_duration_seconds,
            duration_observed_package_count=facts.duration_observed_package_count,
            duration_unknown_package_count=facts.duration_unknown_package_count,
            qc=CollectionTaskQcProgress(
                evaluated_count=evaluated,
                pass_count=facts.pass_count,
                risk_count=facts.risk_count,
                reject_count=facts.reject_count,
                pending_count=facts.pending_count,
                pass_rate=CollectionTaskRatio(
                    numerator=facts.pass_count,
                    denominator=evaluated,
                    value=None if evaluated == 0 else facts.pass_count / evaluated,
                ),
            ),
            attainment=self._attainment(task, facts),
            observed_sources=ManifestObservedSources(
                device_ids=facts.device_ids,
                camera_ids=facts.camera_ids,
                topic_names=facts.topic_names,
            ),
            acceptance=self._acceptance(task, facts),
        )

    def packages(
        self,
        organization_id: str,
        project_id: str,
        collection_task_id: str,
        region_code: str,
    ) -> CollectionTaskPackageList:
        task = self.detail(organization_id, project_id, collection_task_id)
        items = self.repository.packages(
            organization_id,
            project_id,
            collection_task_id,
            region_code,
            task.dataset_id
            or dataset_id_for_collection_task(
                organization_id,
                project_id,
                collection_task_id,
            ),
        )
        return CollectionTaskPackageList(
            collection_task_id=collection_task_id,
            organization_id=organization_id,
            project_id=project_id,
            as_of=utc_now(),
            items=items,
        )


    @staticmethod
    def _acceptance(
        task: CollectionTaskRecord,
        facts: ProgressFacts,
    ) -> CollectionTaskAcceptanceSummary | None:
        has_reviews = (facts.manual_approved_count + facts.manual_returned_count) > 0
        if task.governance is None and not has_reviews:
            return None
        policy = (
            task.governance.acceptance
            if task.governance is not None
            else CollectionTaskAcceptancePolicy()
        )
        reviewed = facts.manual_approved_count + facts.manual_returned_count
        pass_rate_val = None if reviewed == 0 else facts.manual_approved_count / reviewed
        rollback = (
            policy.stage == "PRODUCTION_SAMPLING"
            and reviewed >= policy.min_sample_count
            and pass_rate_val is not None
            and pass_rate_val < policy.rollback_pass_rate_threshold
        )
        effective_stage = "ROLLBACK_FULL" if rollback else policy.stage
        auto_duration = facts.captured_duration_seconds
        sampling_target = (
            max(policy.min_sample_count, math.ceil(facts.pass_count * policy.sampling_ratio))
            if facts.pass_count > 0
            else policy.min_sample_count
        )
        if effective_stage == "PRODUCTION_SAMPLING":
            billable = (
                round(auto_duration * pass_rate_val, 3)
                if auto_duration is not None and pass_rate_val is not None
                else None
            )
            sla_days = policy.production_feedback_sla_days
        else:
            billable = round(facts.manual_approved_duration_seconds, 3) if has_reviews else None
            sla_days = policy.pilot_feedback_sla_days
        return CollectionTaskAcceptanceSummary(
            configured_stage=policy.stage,
            effective_stage=effective_stage,
            rollback_triggered=rollback,
            sampling_ratio=policy.sampling_ratio,
            min_sample_count=policy.min_sample_count,
            sampling_target_count=sampling_target,
            rollback_pass_rate_threshold=policy.rollback_pass_rate_threshold,
            feedback_sla_days=sla_days,
            manual_reviewed_count=reviewed,
            manual_approved_count=facts.manual_approved_count,
            manual_returned_count=facts.manual_returned_count,
            manual_pass_rate=CollectionTaskRatio(
                numerator=facts.manual_approved_count,
                denominator=reviewed,
                value=pass_rate_val,
            ),
            auto_passed_duration_seconds=auto_duration,
            manual_approved_duration_seconds=round(facts.manual_approved_duration_seconds, 3),
            effective_billable_duration_seconds=billable,
            reason_code_counts=dict(facts.reason_code_counts),
        )

    @staticmethod
    def _attainment(
        task: CollectionTaskRecord,
        facts: ProgressFacts,
    ) -> CollectionTaskAttainment:
        """Evaluate explicit goals without changing lifecycle state.

        Repository implementations supply only immutable package/Manifest/QC facts;
        this is the one place where the public target policy is frozen.
        """

        target = task.target
        package_metric = (
            None
            if target is None or target.package_count is None
            else CollectionTaskService._target_metric(
                actual=float(facts.received_package_count),
                target=float(target.package_count),
            )
        )
        duration_metric = (
            None
            if target is None or target.duration_seconds is None
            else CollectionTaskService._target_metric(
                actual=(
                    None
                    if facts.duration_unknown_package_count
                    else facts.captured_duration_seconds
                ),
                target=target.duration_seconds,
            )
        )
        if task.quality_threshold is None:
            quality_status = CollectionTaskQualityRequirementStatus.NOT_CONFIGURED
        elif facts.received_package_count == 0 or facts.pending_count > 0:
            quality_status = CollectionTaskQualityRequirementStatus.PENDING_QC
        elif facts.pass_count / facts.received_package_count >= task.quality_threshold:
            quality_status = CollectionTaskQualityRequirementStatus.MET
        else:
            quality_status = CollectionTaskQualityRequirementStatus.NOT_MET

        configured = (
            package_metric is not None
            or duration_metric is not None
            or task.quality_threshold is not None
        )
        if not configured:
            status = CollectionTaskAttainmentStatus.NOT_CONFIGURED
        else:
            metric_statuses = tuple(
                metric.status for metric in (package_metric, duration_metric) if metric is not None
            )
            metrics_met = all(
                item
                in {
                    CollectionTaskTargetMetricStatus.MET,
                    CollectionTaskTargetMetricStatus.EXCEEDED,
                }
                for item in metric_statuses
            )
            quality_met = quality_status in {
                CollectionTaskQualityRequirementStatus.NOT_CONFIGURED,
                CollectionTaskQualityRequirementStatus.MET,
            }
            if metrics_met and quality_met:
                status = (
                    CollectionTaskAttainmentStatus.EXCEEDED
                    if CollectionTaskTargetMetricStatus.EXCEEDED in metric_statuses
                    else CollectionTaskAttainmentStatus.ATTAINED
                )
            else:
                status = CollectionTaskAttainmentStatus.IN_PROGRESS
        return CollectionTaskAttainment(
            status=status,
            package_count=package_metric,
            duration_seconds=duration_metric,
            quality_threshold=task.quality_threshold,
            quality_status=quality_status,
        )

    @staticmethod
    def _target_metric(*, actual: float | None, target: float) -> CollectionTaskTargetMetric:
        if actual is None:
            return CollectionTaskTargetMetric(
                actual=None,
                target=target,
                progress=None,
                status=CollectionTaskTargetMetricStatus.UNKNOWN,
            )
        status = (
            CollectionTaskTargetMetricStatus.EXCEEDED
            if actual > target
            else CollectionTaskTargetMetricStatus.MET
            if actual == target
            else CollectionTaskTargetMetricStatus.IN_PROGRESS
        )
        return CollectionTaskTargetMetric(
            actual=actual,
            target=target,
            progress=actual / target,
            status=status,
        )

    def _decode_cursor(
        self,
        cursor: str | None,
        *,
        organization_id: str,
        project_id: str,
        status: CollectionTaskStatus | None,
        q: str | None = None,
        notes: str | None = None,
    ) -> tuple[datetime, str] | None:
        if cursor is None:
            return None
        payload = self._cursor.decode(cursor)
        expected_status = None if status is None else status.value
        try:
            if (
                payload["v"] != _CURSOR_VERSION
                or payload["organization_id"] != organization_id
                or payload["project_id"] != project_id
                or payload["status"] != expected_status
                or payload.get("q") != q
                or payload.get("notes") != notes
            ):
                raise ValueError
            created_at = datetime.fromisoformat(str(payload["created_at"]))
            task_id = str(payload["collection_task_id"])
            if created_at.tzinfo is None or not task_id:
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise problem(
                status=400,
                code="INVALID_CURSOR",
                title="Invalid pagination cursor",
                detail="The cursor does not belong to this collection-task query.",
            ) from exc
        return created_at, task_id
