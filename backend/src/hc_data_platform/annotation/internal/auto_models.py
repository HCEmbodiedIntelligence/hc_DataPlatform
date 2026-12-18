"""Data models and provider protocol for automatic annotation jobs."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hc_data_platform.core.errors import problem
from hc_data_platform.core.events import DomainEventEnvelope

from ..models import (
    AnnotationDataBinding,
    AnnotationOperation,
    AnnotationTag,
    AutoAnnotationSamplingReference,
)


class AutoAnnotationInputSelection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    start_step: int = Field(default=0, ge=0)
    end_step: int | None = Field(default=None, gt=0)
    modalities: tuple[str, ...] = Field(default=(), max_length=64)

    @model_validator(mode="after")
    def validate_range_and_modalities(self) -> AutoAnnotationInputSelection:
        if self.end_step is not None and self.start_step >= self.end_step:
            raise ValueError("end_step must be greater than start_step")
        if len(self.modalities) != len(set(self.modalities)):
            raise ValueError("modalities must be unique")
        if any(not value or len(value) > 256 for value in self.modalities):
            raise ValueError("modalities must contain bounded non-empty names")
        return self


class AutoAnnotationUsage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    input_units: int = Field(ge=0)
    output_units: int = Field(ge=0)
    cost_micros: int = Field(ge=0)


class AutoAnnotationProviderRequest(AnnotationDataBinding):
    model_config = ConfigDict(frozen=True, extra="forbid")

    job_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    region_code: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)
    dataset_version: int = Field(ge=1)
    rollout_id: str = Field(min_length=1)
    source_revision: int = Field(ge=0)
    base_lance_version: int | None = Field(ge=1)
    base_step_count: int = Field(ge=1)
    tag_schema_id: str = Field(min_length=1)
    tag_schema_version: int = Field(ge=1)
    model: str = Field(min_length=1, max_length=256)
    input_selection: AutoAnnotationInputSelection
    sampling_reference: AutoAnnotationSamplingReference | None = None


class AutoAnnotationProviderResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tags: tuple[AnnotationTag, ...] = ()
    operations: tuple[AnnotationOperation, ...] = ()
    usage: AutoAnnotationUsage


class AutoAnnotationJob(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    job_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    region_code: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    source_revision: int = Field(ge=0)
    provider: str = Field(min_length=1, max_length=128)
    model: str = Field(min_length=1, max_length=256)
    input_selection: AutoAnnotationInputSelection
    sampling_reference: AutoAnnotationSamplingReference | None = None
    status: Literal["QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED", "APPLIED"]
    progress_percent: int = Field(ge=0, le=100)
    estimated_cost_micros: int = Field(ge=0)
    usage: AutoAnnotationUsage | None = None
    tags: tuple[AnnotationTag, ...] | None = None
    operations: tuple[AnnotationOperation, ...] | None = None
    applied_revision: int | None = Field(default=None, ge=1)
    error_code: str | None = Field(default=None, max_length=128)
    error_message: str | None = Field(default=None, max_length=512)
    created_by: str = Field(min_length=1)
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def validate_state(self) -> AutoAnnotationJob:
        has_result = (
            self.tags is not None and self.operations is not None and self.usage is not None
        )
        if (self.status in {"SUCCEEDED", "APPLIED"}) != has_result:
            raise ValueError("only successful jobs contain provider results")
        if (self.status == "APPLIED") != (self.applied_revision is not None):
            raise ValueError("only applied jobs contain an applied revision")
        return self


class AutoAnnotationProvider(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def models(self) -> tuple[str, ...]: ...

    def estimate_cost_micros(
        self,
        *,
        model: str,
        selection: AutoAnnotationInputSelection,
        base_step_count: int,
    ) -> int: ...

    def annotate(self, request: AutoAnnotationProviderRequest) -> AutoAnnotationProviderResult: ...

Clock = Callable[[], datetime]


def _aware_now(clock: Clock) -> datetime:
    now = clock()
    if now.tzinfo is None:
        raise RuntimeError("automatic annotation clock must be timezone-aware")
    return now.astimezone(timezone.utc)


def _json_items(value: object) -> Sequence[object]:
    decoded = json.loads(value) if isinstance(value, str) else value
    if isinstance(decoded, (str, bytes)) or not isinstance(decoded, Sequence):
        raise RuntimeError("automatic annotation result JSON must be an array")
    return decoded


def _required_outbox_payload(event: DomainEventEnvelope, name: str) -> str:
    value = event.payload.get(name)
    if not isinstance(value, str) or not value:
        raise ValueError(f"automatic annotation outbox event is missing {name}")
    return value


def _idempotency_conflict() -> Exception:
    return problem(
        status=409,
        code="IDEMPOTENCY_KEY_REUSED",
        title="Idempotency key reused",
        detail="The Idempotency-Key was used for a different automatic annotation request.",
    )


def _not_found() -> Exception:
    return problem(
        status=404,
        code="AUTO_ANNOTATION_JOB_NOT_FOUND",
        title="Automatic annotation job not found",
        detail="The job is not visible for this annotation task and scope.",
    )


def _rate_limited(code: str, detail: str) -> Exception:
    return problem(
        status=429,
        code=code,
        title="Automatic annotation limit reached",
        detail=detail,
    )


def _enforce_limits(
    *,
    active: int,
    hourly: int,
    reserved_daily_cost_micros: int,
    estimated_cost_micros: int,
    max_concurrent_jobs: int,
    max_jobs_per_hour: int,
    daily_cost_limit_micros: int,
) -> None:
    if active >= max_concurrent_jobs:
        raise _rate_limited(
            "AUTO_ANNOTATION_CONCURRENCY_LIMIT",
            "Too many jobs are active.",
        )
    if hourly >= max_jobs_per_hour:
        raise _rate_limited(
            "AUTO_ANNOTATION_RATE_LIMIT",
            "The hourly job limit was reached.",
        )
    if reserved_daily_cost_micros + estimated_cost_micros > daily_cost_limit_micros:
        raise _rate_limited(
            "AUTO_ANNOTATION_BUDGET_EXCEEDED",
            "The daily cost limit was reached.",
        )


def _state_conflict(code: str) -> Exception:
    return problem(
        status=409,
        code=code,
        title="Automatic annotation job state changed",
        detail="Refresh the job before trying this action.",
    )
