"""Provider-neutral asynchronous automatic-annotation job orchestration."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Protocol
from uuid import uuid4

from hc_data_platform.core.context import select_request_scope
from hc_data_platform.core.errors import problem
from hc_data_platform.core.events import DomainEventEnvelope
from hc_data_platform.security.auth import AuthContext

from .internal.auto_models import (
    AutoAnnotationInputSelection as AutoAnnotationInputSelection,
)
from .internal.auto_models import (
    AutoAnnotationJob as AutoAnnotationJob,
)
from .internal.auto_models import (
    AutoAnnotationProvider as AutoAnnotationProvider,
)
from .internal.auto_models import (
    AutoAnnotationProviderRequest as AutoAnnotationProviderRequest,
)
from .internal.auto_models import (
    AutoAnnotationProviderResult as AutoAnnotationProviderResult,
)
from .internal.auto_models import (
    AutoAnnotationUsage as AutoAnnotationUsage,
)
from .internal.auto_models import (
    _aware_now as _aware_now,
)
from .internal.auto_models import (
    _enforce_limits as _enforce_limits,
)
from .internal.auto_models import (
    _idempotency_conflict as _idempotency_conflict,
)
from .internal.auto_models import (
    _json_items as _json_items,
)
from .internal.auto_models import (
    _not_found as _not_found,
)
from .internal.auto_models import (
    _rate_limited as _rate_limited,
)
from .internal.auto_models import (
    _required_outbox_payload as _required_outbox_payload,
)
from .internal.auto_models import (
    _state_conflict as _state_conflict,
)
from .internal.auto_postgres import (
    PostgresAutoAnnotationJobRepository as PostgresAutoAnnotationJobRepository,
)
from .internal.auto_postgres import (
    PostgresAutoAnnotationSamplingRepository as PostgresAutoAnnotationSamplingRepository,
)
from .internal.auto_providers import (
    AutoAnnotationOutboxHandler as AutoAnnotationOutboxHandler,
)
from .internal.auto_providers import (
    AutoAnnotationProviderUnavailable as AutoAnnotationProviderUnavailable,
)
from .internal.auto_providers import (
    DeterministicAutoAnnotationProvider as DeterministicAutoAnnotationProvider,
)
from .internal.auto_providers import (
    HttpAutoAnnotationProvider as HttpAutoAnnotationProvider,
)
from .models import (
    AnnotationOperation,
    AnnotationRevision,
    AnnotationTag,
    AnnotationTask,
    AutoAnnotationCapability,
    AutoAnnotationProviderDescriptor,
    AutoAnnotationSamplingReference,
)
from .service import AnnotationService

Clock = Callable[[], datetime]


class AutoAnnotationJobRepository(Protocol):
    def create(
        self,
        job: AutoAnnotationJob,
        *,
        idempotency_key: str,
        request_fingerprint: str,
        max_concurrent_jobs: int,
        max_jobs_per_hour: int,
        daily_cost_limit_micros: int,
        execution_event: DomainEventEnvelope,
    ) -> tuple[AutoAnnotationJob, bool]:
        """Atomically reserve quota and return ``(job, was_created)``."""
        ...

    def get(
        self,
        *,
        project_id: str,
        region_code: str,
        job_id: str,
    ) -> AutoAnnotationJob | None: ...

    def save(
        self,
        job: AutoAnnotationJob,
        *,
        expected_statuses: frozenset[str],
    ) -> bool: ...

    def quota_usage(
        self,
        *,
        project_id: str,
        region_code: str,
        now: datetime,
    ) -> tuple[int, int, int]:
        """Return active jobs, jobs in the trailing hour, and today's cost micros."""
        ...

    def requeue(
        self,
        job: AutoAnnotationJob,
        *,
        expected_statuses: frozenset[str],
        execution_event: DomainEventEnvelope,
    ) -> bool: ...

    def append_audit(
        self,
        *,
        job: AutoAnnotationJob,
        actor_id: str,
        request_id: str,
        action: str,
        details: Mapping[str, object],
        occurred_at: datetime,
    ) -> None: ...


class AutoAnnotationSamplingRepository(Protocol):
    def get_for_task(self, task: AnnotationTask) -> AutoAnnotationSamplingReference | None: ...


class AutoAnnotationJobService:
    def __init__(
        self,
        annotation: AnnotationService,
        repository: AutoAnnotationJobRepository,
        providers: Sequence[AutoAnnotationProvider],
        *,
        max_concurrent_jobs_per_project: int = 4,
        max_jobs_per_hour: int = 60,
        daily_cost_limit_micros: int = 5_000_000,
        sampling_repository: AutoAnnotationSamplingRepository | None = None,
        require_sampling_manifest: bool = False,
        clock: Clock = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._annotation = annotation
        self._repository = repository
        self._providers = {provider.name: provider for provider in providers}
        if len(self._providers) != len(providers):
            raise ValueError("automatic annotation provider names must be unique")
        self._max_concurrent = max_concurrent_jobs_per_project
        self._max_hourly = max_jobs_per_hour
        self._daily_cost = daily_cost_limit_micros
        self._sampling = sampling_repository
        self._require_sampling = require_sampling_manifest
        self._clock = clock

    def capability(self) -> AutoAnnotationCapability:
        providers = tuple(
            AutoAnnotationProviderDescriptor(provider=name, models=provider.models)
            for name, provider in sorted(self._providers.items())
        )
        return AutoAnnotationCapability(
            enabled=bool(providers),
            code=None if providers else "PROVIDER_UNAVAILABLE",
            providers=providers,
            max_concurrent_jobs_per_project=self._max_concurrent,
            max_jobs_per_hour=self._max_hourly,
            daily_cost_limit_micros=self._daily_cost,
        )

    def create(
        self,
        *,
        auth: AuthContext,
        task_id: str,
        source_revision: int,
        provider_name: str,
        model: str,
        input_selection: AutoAnnotationInputSelection,
        idempotency_key: str,
        request_id: str,
    ) -> AutoAnnotationJob:
        task = self._annotation.read_task(task_id, auth)
        self._authorize_write(auth, task)
        self._annotation.get_revision(task_id, source_revision, auth)
        provider = self._provider(provider_name, model)
        base_step_count = task.base_step_count
        if base_step_count is None:
            raise problem(
                status=409,
                code="AUTO_ANNOTATION_INPUT_UNAVAILABLE",
                title="Automatic annotation input is unavailable",
                detail="The annotation task has no immutable step-count snapshot.",
            )
        end_step = input_selection.end_step or base_step_count
        if end_step > base_step_count:
            raise problem(
                status=422,
                code="AUTO_ANNOTATION_INPUT_RANGE_INVALID",
                title="Automatic annotation input range is invalid",
                detail="The selected step range must fit the task's immutable Lance snapshot.",
            )
        normalized_selection = input_selection.model_copy(update={"end_step": end_step})
        sampling_reference = None if self._sampling is None else self._sampling.get_for_task(task)
        if self._require_sampling and sampling_reference is None:
            raise problem(
                status=409,
                code="AUTO_ANNOTATION_SAMPLING_UNAVAILABLE",
                title="Automatic annotation sampling is unavailable",
                detail=(
                    "This task has no verified ingest FrameSelectionManifest; "
                    "full-rate inference is disabled."
                ),
            )
        estimated = provider.estimate_cost_micros(
            model=model,
            selection=normalized_selection,
            base_step_count=base_step_count,
        )
        now = _aware_now(self._clock)
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "task_id": task_id,
                    "source_revision": source_revision,
                    "provider": provider_name,
                    "model": model,
                    "selection": normalized_selection.model_dump(mode="json"),
                    "sampling_reference": (
                        None
                        if sampling_reference is None
                        else sampling_reference.model_dump(mode="json")
                    ),
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        candidate = AutoAnnotationJob(
            job_id=str(uuid4()),
            project_id=task.project_id,
            region_code=task.region_code or "",
            task_id=task_id,
            source_revision=source_revision,
            provider=provider_name,
            model=model,
            input_selection=normalized_selection,
            sampling_reference=sampling_reference,
            status="QUEUED",
            progress_percent=0,
            estimated_cost_micros=estimated,
            created_by=auth.subject_id,
            created_at=now,
            updated_at=now,
        )
        execution_event = DomainEventEnvelope(
            event_type=AutoAnnotationOutboxHandler.EVENT_TYPE,
            aggregate_type="AUTO_ANNOTATION_JOB",
            aggregate_id=candidate.job_id,
            project_id=candidate.project_id,
            region_code=candidate.region_code,
            occurred_at=now,
            trace_id=request_id,
            payload={"task_id": candidate.task_id, "job_id": candidate.job_id},
        )
        job, was_created = self._repository.create(
            candidate,
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
            max_concurrent_jobs=self._max_concurrent,
            max_jobs_per_hour=self._max_hourly,
            daily_cost_limit_micros=self._daily_cost,
            execution_event=execution_event,
        )
        if was_created:
            self._audit(job, auth.subject_id, request_id, "annotation.auto_job.queued", {}, now)
        return job

    def get(self, *, auth: AuthContext, task_id: str, job_id: str) -> AutoAnnotationJob:
        task = self._annotation.read_task(task_id, auth)
        job = self._repository.get(
            project_id=task.project_id,
            region_code=task.region_code or "",
            job_id=job_id,
        )
        if job is None or job.task_id != task_id:
            raise _not_found()
        return job

    def run(
        self,
        *,
        auth: AuthContext,
        task_id: str,
        job_id: str,
        request_id: str,
    ) -> None:
        job = self.get(auth=auth, task_id=task_id, job_id=job_id)
        # Core outbox delivery is at-least-once: a worker may die after the
        # job reached RUNNING but before it marked the envelope dispatched.
        # Re-entering a RUNNING job is safe because the production provider
        # request carries its stable job id as Idempotency-Key.
        if job.status not in {"QUEUED", "RUNNING"}:
            return
        task = self._annotation.read_task(task_id, auth)
        if job.status == "QUEUED":
            running = job.model_copy(
                update={
                    "status": "RUNNING",
                    "progress_percent": 10,
                    "updated_at": _aware_now(self._clock),
                }
            )
            if not self._repository.save(running, expected_statuses=frozenset({"QUEUED"})):
                return
        else:
            running = job
        try:
            provider = self._provider(job.provider, job.model)
            base_step_count = task.base_step_count
            if base_step_count is None:
                raise RuntimeError(
                    "automatic annotation task lost its immutable step-count snapshot"
                )
            result = provider.annotate(
                AutoAnnotationProviderRequest(
                    job_id=job_id,
                    project_id=task.project_id,
                    region_code=task.region_code or "",
                    task_id=task.task_id,
                    dataset_id=task.dataset_id,
                    dataset_version=task.dataset_version,
                    rollout_id=task.rollout_id,
                    source_revision=job.source_revision,
                    base_lance_version=task.base_lance_version,
                    data_ref=task.data_ref,
                    base_step_count=base_step_count,
                    tag_schema_id=task.tag_schema_id,
                    tag_schema_version=task.tag_schema_version,
                    model=job.model,
                    input_selection=job.input_selection,
                    sampling_reference=job.sampling_reference,
                )
            )
            current = self._repository.get(
                project_id=job.project_id,
                region_code=job.region_code,
                job_id=job_id,
            )
            if current is None or current.status == "CANCELLED":
                return
            completed = running.model_copy(
                update={
                    "status": "SUCCEEDED",
                    "progress_percent": 100,
                    "tags": result.tags,
                    "operations": result.operations,
                    "usage": result.usage,
                    "updated_at": _aware_now(self._clock),
                }
            )
            if self._repository.save(completed, expected_statuses=frozenset({"RUNNING"})):
                self._audit(
                    completed,
                    "system",
                    request_id,
                    "annotation.auto_job.completed",
                    {"cost_micros": result.usage.cost_micros},
                    completed.updated_at,
                )
        except Exception as exc:
            code = (
                "AUTO_ANNOTATION_PROVIDER_UNAVAILABLE"
                if isinstance(exc, AutoAnnotationProviderUnavailable)
                else "AUTO_ANNOTATION_FAILED"
            )
            failed = running.model_copy(
                update={
                    "status": "FAILED",
                    "error_code": code,
                    "error_message": (
                        str(exc)[:512]
                        if isinstance(exc, AutoAnnotationProviderUnavailable)
                        else "Automatic annotation failed."
                    ),
                    "updated_at": _aware_now(self._clock),
                }
            )
            self._repository.save(failed, expected_statuses=frozenset({"RUNNING"}))

    def cancel(
        self,
        *,
        auth: AuthContext,
        task_id: str,
        job_id: str,
        request_id: str,
    ) -> AutoAnnotationJob:
        job = self.get(auth=auth, task_id=task_id, job_id=job_id)
        self._authorize_write(auth, self._annotation.read_task(task_id, auth))
        if job.status not in {"QUEUED", "RUNNING"}:
            raise _state_conflict("AUTO_ANNOTATION_CANCEL_NOT_ALLOWED")
        now = _aware_now(self._clock)
        cancelled = job.model_copy(update={"status": "CANCELLED", "updated_at": now})
        if not self._repository.save(cancelled, expected_statuses=frozenset({"QUEUED", "RUNNING"})):
            raise _state_conflict("AUTO_ANNOTATION_STATE_CHANGED")
        self._audit(
            cancelled, auth.subject_id, request_id, "annotation.auto_job.cancelled", {}, now
        )
        return cancelled

    def retry(
        self,
        *,
        auth: AuthContext,
        task_id: str,
        job_id: str,
        request_id: str,
    ) -> AutoAnnotationJob:
        job = self.get(auth=auth, task_id=task_id, job_id=job_id)
        self._authorize_write(auth, self._annotation.read_task(task_id, auth))
        if job.status not in {"FAILED", "CANCELLED"}:
            raise _state_conflict("AUTO_ANNOTATION_RETRY_NOT_ALLOWED")
        now = _aware_now(self._clock)
        queued = job.model_copy(
            update={
                "status": "QUEUED",
                "progress_percent": 0,
                "error_code": None,
                "error_message": None,
                "updated_at": now,
            }
        )
        execution_event = DomainEventEnvelope(
            event_type=AutoAnnotationOutboxHandler.EVENT_TYPE,
            aggregate_type="AUTO_ANNOTATION_JOB",
            aggregate_id=queued.job_id,
            project_id=queued.project_id,
            region_code=queued.region_code,
            occurred_at=now,
            trace_id=request_id,
            payload={"task_id": queued.task_id, "job_id": queued.job_id},
        )
        if not self._repository.requeue(
            queued,
            expected_statuses=frozenset({"FAILED", "CANCELLED"}),
            execution_event=execution_event,
        ):
            raise _state_conflict("AUTO_ANNOTATION_STATE_CHANGED")
        self._audit(queued, auth.subject_id, request_id, "annotation.auto_job.retried", {}, now)
        return queued

    def apply(
        self,
        *,
        auth: AuthContext,
        task_id: str,
        job_id: str,
        expected_revision: int,
        if_match: str,
        tags: Sequence[AnnotationTag] | None,
        operations: Sequence[AnnotationOperation] | None,
        request_id: str,
    ) -> AnnotationRevision:
        job = self.get(auth=auth, task_id=task_id, job_id=job_id)
        task = self._annotation.read_task(task_id, auth)
        self._authorize_write(auth, task)
        if job.status != "SUCCEEDED" or job.tags is None or job.operations is None:
            raise _state_conflict("AUTO_ANNOTATION_APPLY_NOT_ALLOWED")
        if expected_revision != job.source_revision or task.current_revision != job.source_revision:
            raise problem(
                status=409,
                code="AUTO_ANNOTATION_SOURCE_REVISION_CHANGED",
                title="Automatic annotation source revision changed",
                detail="Create a new job from the current immutable annotation revision.",
            )
        revision = self._annotation.save_draft(
            task_id,
            auth,
            tuple(job.operations if operations is None else operations),
            tags=tuple(job.tags if tags is None else tags),
            expected_revision=expected_revision,
            if_match=if_match,
            client_mutation_id=f"auto-annotation:{job_id}:apply",
        )
        now = _aware_now(self._clock)
        applied = job.model_copy(
            update={"status": "APPLIED", "applied_revision": revision.revision, "updated_at": now}
        )
        if not self._repository.save(applied, expected_statuses=frozenset({"SUCCEEDED"})):
            raise _state_conflict("AUTO_ANNOTATION_STATE_CHANGED")
        self._audit(
            applied,
            auth.subject_id,
            request_id,
            "annotation.auto_job.applied",
            {"applied_revision": revision.revision},
            now,
        )
        return revision

    def _provider(self, name: str, model: str) -> AutoAnnotationProvider:
        provider = self._providers.get(name)
        if provider is None or model not in provider.models:
            raise problem(
                status=503,
                code="AUTO_ANNOTATION_PROVIDER_UNAVAILABLE",
                title="Automatic annotation provider unavailable",
                detail="The selected provider or model is not configured.",
            )
        return provider

    @staticmethod
    def _authorize_write(auth: AuthContext, task: AnnotationTask) -> None:
        auth.require_capability("annotation.edit", task.project_id)
        select_request_scope(task.project_id, task.region_code)

    def _audit(
        self,
        job: AutoAnnotationJob,
        actor_id: str,
        request_id: str,
        action: str,
        details: Mapping[str, object],
        occurred_at: datetime,
    ) -> None:
        self._repository.append_audit(
            job=job,
            actor_id=actor_id,
            request_id=request_id,
            action=action,
            details=details,
            occurred_at=occurred_at,
        )
