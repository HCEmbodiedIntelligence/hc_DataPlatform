"""Sharded Temporal delivery workflow for all export formats."""

from __future__ import annotations

import asyncio
import os
import time
from datetime import timedelta
from typing import Any

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, CancelledError

with workflow.unsafe.imports_passed_through():
    from pydantic import BaseModel, ConfigDict, Field

EPISODE_DELIVERY_WORKFLOW = "EpisodeDeliveryWorkflow"
PREPARE_DELIVERY_WORKSPACE = "delivery.prepare_workspace"
BUILD_DELIVERY_SHARD = "delivery.build_shard"
FINALIZE_DELIVERY_ARCHIVE = "delivery.finalize_archive"
FAIL_DELIVERY_JOB = "delivery.fail_job"


def export_task_queue(main_task_queue: str) -> str:
    return os.getenv("HC_EXPORT_TEMPORAL_TASK_QUEUE", f"{main_task_queue}-export")


class EpisodeDeliveryWorkflowInput(BaseModel):
    model_config = ConfigDict(frozen=True)
    organization_id: str
    project_id: str
    region_code: str
    job_id: str
    generation: int = Field(ge=1)


class _DeliveryStepInput(BaseModel):
    model_config = ConfigDict(frozen=True)
    organization_id: str
    project_id: str
    region_code: str
    job_id: str
    generation: int = Field(ge=1)
    lease_token: str


class _DeliveryShardInput(_DeliveryStepInput):
    start_index: int = Field(ge=0)
    end_index: int = Field(ge=1)


class _DeliveryFailInput(_DeliveryStepInput):
    error_code: str


class _PreparedDelivery(BaseModel):
    status: str
    shards: list[list[int]] = Field(default_factory=list)


def _throttled_activity_heartbeat(details: Any, interval_seconds: float = 10.0):
    last = [0.0]

    def _emit() -> None:
        now = time.monotonic()
        if now - last[0] >= interval_seconds:
            last[0] = now
            activity.heartbeat(details)

    return _emit


def _deliveries_service():
    from . import activities

    pkgs = activities._require(
        activities.current_activity_dependencies().episode_packages, "episode_packages"
    )
    return activities._require(pkgs.deliveries, "episode_packages.deliveries")


@activity.defn(name=PREPARE_DELIVERY_WORKSPACE)
def prepare_delivery_workspace(payload: _DeliveryStepInput) -> _PreparedDelivery:
    from . import activities

    with activities._worker_scope(
        payload.project_id,
        payload.region_code,
        payload.job_id,
        organization_id=payload.organization_id,
    ):
        result = _deliveries_service().prepare_workflow_shards(
            payload.job_id, payload.generation, payload.lease_token
        )
        return _PreparedDelivery.model_validate(result)


@activity.defn(name=BUILD_DELIVERY_SHARD)
def build_delivery_shard(payload: _DeliveryShardInput) -> int:
    from . import activities

    hb = _throttled_activity_heartbeat({"start": payload.start_index, "end": payload.end_index})
    hb()
    with activities._worker_scope(
        payload.project_id,
        payload.region_code,
        payload.job_id,
        organization_id=payload.organization_id,
    ):
        return _deliveries_service().build_workflow_shard(
            payload.job_id,
            payload.generation,
            payload.lease_token,
            payload.start_index,
            payload.end_index,
            on_heartbeat=hb,
        )


@activity.defn(name=FINALIZE_DELIVERY_ARCHIVE)
def finalize_delivery_archive(payload: _DeliveryStepInput) -> str:
    from . import activities

    hb = _throttled_activity_heartbeat({"phase": "finalize"})
    hb()
    with activities._worker_scope(
        payload.project_id,
        payload.region_code,
        payload.job_id,
        organization_id=payload.organization_id,
    ):
        return _deliveries_service().finalize_workflow_delivery(
            payload.job_id, payload.generation, payload.lease_token, on_heartbeat=hb
        )


@activity.defn(name=FAIL_DELIVERY_JOB)
def fail_delivery_job(payload: _DeliveryFailInput) -> None:
    from . import activities

    with activities._worker_scope(
        payload.project_id,
        payload.region_code,
        payload.job_id,
        organization_id=payload.organization_id,
    ):
        _deliveries_service().fail_workflow_delivery(
            payload.job_id, payload.generation, payload.lease_token, payload.error_code
        )


@workflow.defn(name=EPISODE_DELIVERY_WORKFLOW)
class EpisodeDeliveryWorkflow:
    @workflow.run
    async def run(self, request: EpisodeDeliveryWorkflowInput) -> str:
        lease_token = str(workflow.uuid4())
        step = _DeliveryStepInput(
            organization_id=request.organization_id,
            project_id=request.project_id,
            region_code=request.region_code,
            job_id=request.job_id,
            generation=request.generation,
            lease_token=lease_token,
        )
        retry = RetryPolicy(
            initial_interval=timedelta(seconds=2),
            backoff_coefficient=2.0,
            maximum_interval=timedelta(seconds=30),
            maximum_attempts=3,
        )
        try:
            prepared = await workflow.execute_activity(
                PREPARE_DELIVERY_WORKSPACE,
                step,
                result_type=_PreparedDelivery,
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=retry,
            )
            if prepared.status != "prepared":
                return prepared.status

            if prepared.shards:
                sem = asyncio.Semaphore(4)

                async def _run_shard(bounds: list[int]) -> int:
                    async with sem:
                        return await workflow.execute_activity(
                            BUILD_DELIVERY_SHARD,
                            _DeliveryShardInput(
                                organization_id=request.organization_id,
                                project_id=request.project_id,
                                region_code=request.region_code,
                                job_id=request.job_id,
                                generation=request.generation,
                                lease_token=lease_token,
                                start_index=bounds[0],
                                end_index=bounds[1],
                            ),
                            result_type=int,
                            start_to_close_timeout=timedelta(hours=2),
                            heartbeat_timeout=timedelta(seconds=120),
                            retry_policy=retry,
                        )

                await asyncio.gather(*(_run_shard(bounds) for bounds in prepared.shards))

            return await workflow.execute_activity(
                FINALIZE_DELIVERY_ARCHIVE,
                step,
                result_type=str,
                start_to_close_timeout=timedelta(hours=4),
                heartbeat_timeout=timedelta(seconds=120),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=5),
                    backoff_coefficient=2.0,
                    maximum_interval=timedelta(seconds=30),
                    maximum_attempts=2,
                ),
            )
        except CancelledError:
            raise
        except ActivityError:
            await workflow.execute_activity(
                FAIL_DELIVERY_JOB,
                _DeliveryFailInput(
                    organization_id=request.organization_id,
                    project_id=request.project_id,
                    region_code=request.region_code,
                    job_id=request.job_id,
                    generation=request.generation,
                    lease_token=lease_token,
                    error_code="EPISODE_DELIVERY_PACKAGING_FAILED",
                ),
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
            return "failed"


DELIVERY_ACTIVITIES = (
    prepare_delivery_workspace,
    build_delivery_shard,
    finalize_delivery_archive,
    fail_delivery_job,
)
