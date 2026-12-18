"""Shared Temporal workflow retry policies, activity helpers, and job lifecycle."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar, cast

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    CancelledError,
)
from temporalio.workflow import ActivityCancellationType

with workflow.unsafe.imports_passed_through():

    from .models import (
        AutomaticAnnotationActivityInput,
        AutomaticAnnotationActivityOutput,
        ContinuousEpisodeStateActivityInput,
        JobRecord,
        JobStatus,
    )
    from .names import (
        CONTINUOUS_CONTROL_ACTIVITIES,
        CONTINUOUS_EPISODE_WORKFLOW,
        CREATE_ANNOTATION_TASK_ACTIVITY,
        control_task_queue,
    )

_ResultT = TypeVar("_ResultT")
NON_RETRYABLE_ERROR_TYPES = (
    "WORKFLOW_PORT_NOT_CONFIGURED",
    "VALIDATION_FAILED",
    "RAW_VERIFICATION_REJECTED",
    "LANCE_CATALOG_CONFLICT",
    "LANCE_SCHEMA_INCOMPATIBLE",
    "NO_ELIGIBLE_ROLLOUTS",
    "DATASET_VERSION_IMMUTABLE",
    "EXPORT_FORMAT_DISABLED",
    "EXPORT_SOURCE_INCOMPLETE",
)

ACTIVITY_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
    maximum_attempts=8,
    non_retryable_error_types=NON_RETRYABLE_ERROR_TYPES,
)


@dataclass(frozen=True, slots=True)
class ActivityPolicy:
    start_to_close: timedelta
    schedule_to_close: timedelta
    heartbeat: timedelta


STANDARD_ACTIVITY = ActivityPolicy(
    start_to_close=timedelta(minutes=10),
    schedule_to_close=timedelta(minutes=30),
    heartbeat=timedelta(seconds=30),
)
LONG_ACTIVITY = ActivityPolicy(
    start_to_close=timedelta(hours=1),
    schedule_to_close=timedelta(hours=6),
    heartbeat=timedelta(seconds=30),
)
COMMIT_ACTIVITY = ActivityPolicy(
    start_to_close=timedelta(minutes=5),
    schedule_to_close=timedelta(minutes=30),
    heartbeat=timedelta(seconds=15),
)


async def _execute_activity(
    name: str,
    argument: Any,
    result_type: type[_ResultT],
    policy: ActivityPolicy,
    *,
    task_queue: str | None = None,
    cancellation_type: ActivityCancellationType = ActivityCancellationType.TRY_CANCEL,
) -> _ResultT:
    if (
        task_queue is None
        and name in CONTINUOUS_CONTROL_ACTIVITIES
        and workflow.info().workflow_type == CONTINUOUS_EPISODE_WORKFLOW
    ):
        # Version each logical step: a past state update must replay unchanged,
        # while a future READY update in that same execution can use control slots.
        phase = name
        if isinstance(argument, ContinuousEpisodeStateActivityInput):
            phase += f":{argument.new_status.value}"
        if workflow.patched(f"continuous-episode-control-queue-v1:{phase}"):
            task_queue = control_task_queue(workflow.info().task_queue)
    result = await workflow.execute_activity(
        name,
        argument,
        result_type=result_type,
        start_to_close_timeout=policy.start_to_close,
        schedule_to_close_timeout=policy.schedule_to_close,
        heartbeat_timeout=policy.heartbeat,
        retry_policy=ACTIVITY_RETRY_POLICY,
        cancellation_type=cancellation_type,
        task_queue=task_queue,
    )
    return cast(_ResultT, result)


async def _create_optional_annotation(
    request: AutomaticAnnotationActivityInput,
) -> tuple[AutomaticAnnotationActivityOutput, dict[str, Any]]:
    decoupled = workflow.patched("ingest-annotation-independent-v1")
    if decoupled:
        request = request.model_copy(update={"allow_unconfigured": True})
    try:
        result = await _execute_activity(
            CREATE_ANNOTATION_TASK_ACTIVITY,
            request,
            AutomaticAnnotationActivityOutput,
            STANDARD_ACTIVITY,
        )
    except ActivityError as exc:
        if not decoupled or _is_cancellation(exc):
            raise
        result = AutomaticAnnotationActivityOutput(status="FAILED")
    if not decoupled:
        return result, {}
    return result, {
        "data_readable": True,
        "annotation_status": result.status,
        "annotation_retry": request.model_dump(mode="json") if result.status != "CREATED" else None,
        "annotation_complete": False,
    }


def _error_code(error: BaseException) -> str:
    current: BaseException | None = error
    code = type(error).__name__
    while current is not None:
        if isinstance(current, ApplicationError) and current.type:
            code = current.type
            break
        cause = current.__cause__
        current = cause if isinstance(cause, BaseException) else None
    # The raw-ingest job mirror accepts only uppercase machine codes. Python
    # exception names must not make persistence of the original failure fail too.
    code = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", code)
    return re.sub(r"[^A-Z0-9_]+", "_", code.upper()).strip("_") or "WORKFLOW_FAILED"


def _is_cancellation(error: BaseException) -> bool:
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, (asyncio.CancelledError, CancelledError)):
            return True
        current = current.__cause__
    return False


INGEST_RETRYABLE_ERRORS = frozenset(
    {
        "ALIGNED_MEDIA_GENERATION_CANCELLED",
        "ALIGNED_MEDIA_VERSION_CONFLICT",
        "ACTIVITY_ERROR",
        "TIMEOUT_ERROR",
        "CONNECTION_ERROR",
        "LANCE_CATALOG_INDEX_PENDING",
        "LANCE_RECONCILIATION_REQUIRED",
    }
)


def _datetime_ns(value: datetime) -> int:
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = value.astimezone(timezone.utc) - epoch
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


class _JobLifecycle:
    _job: JobRecord | None

    def __init__(self) -> None:
        self._job = None

    def _begin(self, *, job_type: str, project_id: str, resource_id: str) -> None:
        info = workflow.info()
        now = workflow.now()
        self._job = JobRecord(
            job_id=info.workflow_id,
            workflow_id=info.workflow_id,
            workflow_run_id=info.run_id,
            job_type=job_type,
            project_id=project_id,
            resource_id=resource_id,
            status=JobStatus.RUNNING,
            stage="starting",
            attempt=info.attempt,
            created_at=info.workflow_start_time,
            updated_at=now,
        )

    def _record(self) -> JobRecord:
        if self._job is None:
            raise RuntimeError("workflow job state is not initialized")
        return self._job

    def _stage(self, stage: str) -> None:
        self._job = self._record().model_copy(update={"stage": stage, "updated_at": workflow.now()})

    def _finish(
        self,
        status: JobStatus,
        *,
        result: dict[str, Any] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> JobRecord:
        self._job = self._record().model_copy(
            update={
                "status": status,
                "stage": ("completed" if status is JobStatus.SUCCEEDED else self._record().stage),
                "result": result,
                "error_code": error_code,
                "error_message": error_message,
                "updated_at": workflow.now(),
            }
        )
        return self._job

    def _technical_failure(self, error: BaseException) -> JobRecord:
        return self._finish(
            JobStatus.TECHNICAL_FAILED,
            error_code=_error_code(error),
            error_message=str(error),
        )

    def _cancelled(self) -> None:
        self._job = self._record().model_copy(
            update={
                "status": JobStatus.CANCELLED,
                "stage": "cancelled",
                "cancellation_requested": True,
                "updated_at": workflow.now(),
            }
        )


