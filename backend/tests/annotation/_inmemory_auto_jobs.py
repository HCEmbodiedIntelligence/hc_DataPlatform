"""Test-only in-memory auto-annotation job repositories moved from src/."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from threading import RLock
from typing import Any

from hc_data_platform.annotation.auto_jobs import (
    AutoAnnotationJob,
    _enforce_limits,
    _idempotency_conflict,
)
from hc_data_platform.annotation.models import (
    AnnotationTask,
    AutoAnnotationSamplingReference,
)
from hc_data_platform.core.events import DomainEventEnvelope


class InMemoryAutoAnnotationSamplingRepository:
    def __init__(
        self, references: Mapping[str, AutoAnnotationSamplingReference] | None = None
    ) -> None:
        self.references = dict(references or {})

    def get_for_task(self, task: AnnotationTask) -> AutoAnnotationSamplingReference | None:
        return self.references.get(task.task_id)


class InMemoryAutoAnnotationJobRepository:
    def __init__(self) -> None:
        self.jobs: dict[str, AutoAnnotationJob] = {}
        self.receipts: dict[tuple[str, str, str, str], tuple[str, str]] = {}
        self.audit_events: list[dict[str, object]] = []
        self.execution_events: list[DomainEventEnvelope] = []
        self._lock = RLock()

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
        key = (job.project_id, job.region_code, job.task_id, idempotency_key)
        with self._lock:
            existing = self.receipts.get(key)
            if existing is not None:
                fingerprint, job_id = existing
                if fingerprint != request_fingerprint:
                    raise _idempotency_conflict()
                return self.jobs[job_id], False
            active, hourly, daily = self._quota_usage_locked(
                project_id=job.project_id,
                region_code=job.region_code,
                now=job.created_at,
            )
            _enforce_limits(
                active=active,
                hourly=hourly,
                reserved_daily_cost_micros=daily,
                estimated_cost_micros=job.estimated_cost_micros,
                max_concurrent_jobs=max_concurrent_jobs,
                max_jobs_per_hour=max_jobs_per_hour,
                daily_cost_limit_micros=daily_cost_limit_micros,
            )
            self.jobs[job.job_id] = job
            self.receipts[key] = (request_fingerprint, job.job_id)
            self.execution_events.append(execution_event)
            return job, True

    def get(
        self,
        *,
        project_id: str,
        region_code: str,
        job_id: str,
    ) -> AutoAnnotationJob | None:
        with self._lock:
            job = self.jobs.get(job_id)
            if job is None or (job.project_id, job.region_code) != (project_id, region_code):
                return None
            return job

    def save(
        self,
        job: AutoAnnotationJob,
        *,
        expected_statuses: frozenset[str],
    ) -> bool:
        with self._lock:
            current = self.jobs.get(job.job_id)
            if current is None or current.status not in expected_statuses:
                return False
            self.jobs[job.job_id] = job
            return True

    def quota_usage(
        self,
        *,
        project_id: str,
        region_code: str,
        now: datetime,
    ) -> tuple[int, int, int]:
        with self._lock:
            return self._quota_usage_locked(
                project_id=project_id,
                region_code=region_code,
                now=now,
            )

    def _quota_usage_locked(
        self,
        *,
        project_id: str,
        region_code: str,
        now: datetime,
    ) -> tuple[int, int, int]:
        scoped = tuple(
            job
            for job in self.jobs.values()
            if (job.project_id, job.region_code) == (project_id, region_code)
        )
        active = sum(job.status in {"QUEUED", "RUNNING"} for job in scoped)
        hourly = sum(job.created_at >= now - timedelta(hours=1) for job in scoped)
        daily = sum(
            job.usage.cost_micros if job.usage is not None else job.estimated_cost_micros
            for job in scoped
            if job.created_at.date() == now.date()
        )
        return active, hourly, daily

    def requeue(
        self,
        job: AutoAnnotationJob,
        *,
        expected_statuses: frozenset[str],
        execution_event: DomainEventEnvelope,
    ) -> bool:
        with self._lock:
            current = self.jobs.get(job.job_id)
            if current is None or current.status not in expected_statuses:
                return False
            self.jobs[job.job_id] = job
            self.execution_events.append(execution_event)
            return True

    def append_audit(self, **event: Any) -> None:
        with self._lock:
            self.audit_events.append(dict(event))
