"""Worker-local activity dependency registry, heartbeats, and execution fences."""

from __future__ import annotations

import asyncio
import sys
import hashlib
import logging
import os
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from typing import cast, TypeVar

from pydantic import ValidationError
from temporalio import activity
from temporalio.exceptions import ApplicationError

from hc_data_platform.annotation.automation import (
    AutomaticAnnotationBlocked,
)
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.core.observability import (
    WORKFLOW_FAILURES,
)
from hc_data_platform.episode_store.validation_cache import PackageChangedDuringValidation
from hc_data_platform.lance_catalog.service import (
    CatalogConflictError,
    CatalogError,
    SchemaIncompatibleError,
)
from hc_data_platform.lerobot_imports.cache import SourceCacheLimitExceeded
from hc_data_platform.platform_control.maintenance_contract import MaintenanceContractError
from hc_data_platform.platform_ops.maintenance import (
    EnvironmentId,
    MaintenanceWriteGate,
    SafeActorId,
    writer_permit_scope,
)

from .execution import ActivityExecutionScope

from .activity_ports import ActivityDependencies, WorkflowPortNotConfigured

_HEARTBEAT_INTERVAL_SECONDS = 5.0
_T = TypeVar("_T")
logger = logging.getLogger(__name__)

_dependencies = ActivityDependencies()
_maintenance_gate: MaintenanceWriteGate | None = None
_maintenance_environment_id: EnvironmentId = "local"
_maintenance_instance_id: SafeActorId = "unconfigured-worker"

# MP4 encoding is CPU-heavy. Temporal may have hundreds of ingest workflows
# queued, but a worker must only transcode a small, fixed number at once. Tasks
# waiting here remain async and heartbeat instead of occupying executor threads.
_MEDIA_ACTIVITY_CONCURRENCY = max(1, int(os.getenv("HC_MEDIA_MAX_CONCURRENT_GENERATIONS", "2")))
_MEDIA_ACTIVITY_SLOTS = asyncio.Semaphore(_MEDIA_ACTIVITY_CONCURRENCY)


def configure_activity_dependencies(dependencies: ActivityDependencies) -> None:
    """Configure worker-local port adapters before polling the task queue."""

    global _dependencies
    _dependencies = dependencies
    act_mod = sys.modules.get("hc_data_platform.workflow.activities")
    if act_mod is not None:
        act_mod.__dict__["_dependencies"] = dependencies


def current_activity_dependencies() -> ActivityDependencies:
    act_mod = sys.modules.get("hc_data_platform.workflow.activities")
    if act_mod is not None and "_dependencies" in act_mod.__dict__:
        return cast(ActivityDependencies, act_mod.__dict__["_dependencies"])
    return _dependencies


def configure_activity_maintenance(
    gate: MaintenanceWriteGate | None,
    *,
    environment_id: EnvironmentId = "local",
    instance_id: SafeActorId = "unconfigured-worker",
) -> None:
    """Bind the process-global worker fence before Temporal begins polling."""

    global _maintenance_gate, _maintenance_environment_id, _maintenance_instance_id
    _maintenance_gate = gate
    _maintenance_environment_id = environment_id
    _maintenance_instance_id = instance_id


def _require(value: _T | None, name: str) -> _T:
    if value is None:
        raise WorkflowPortNotConfigured(f"workflow activity port {name!r} is not configured")
    return value


def _worker_scope(
    project_id: str | None,
    region_code: str | None,
    resource_id: str,
    *,
    organization_id: str | None = None,
) -> AbstractContextManager[None]:
    # Historical activity functions retain their configured boundary. New adapters
    # receive an independent ExecutionScope instance from worker composition.
    return ActivityExecutionScope(
        _maintenance_gate,
        _maintenance_environment_id,
        _maintenance_instance_id,
    )(project_id, region_code, resource_id, organization_id=organization_id)


@contextmanager
def _media_attempt_scope(resource_id: str) -> Iterator[None]:
    resource_digest = hashlib.sha256(resource_id.encode()).hexdigest()[:24]
    with writer_permit_scope(
        _maintenance_gate,
        environment_id=_maintenance_environment_id,
        writer_id=f"aligned-media:{_maintenance_instance_id}:{resource_digest}",
        writer_kind="aligned_media_attempt",
    ):
        yield


def _heartbeat(stage: str, state: str) -> None:
    activity.heartbeat({"stage": stage, "state": state})


def _active_heartbeat() -> tuple[Callable[[str, str], None], float]:
    act_mod = sys.modules.get("hc_data_platform.workflow.activities")
    hb = getattr(act_mod, "_heartbeat", _heartbeat) if act_mod is not None else _heartbeat
    interval = (
        getattr(act_mod, "_HEARTBEAT_INTERVAL_SECONDS", _HEARTBEAT_INTERVAL_SECONDS)
        if act_mod is not None
        else _HEARTBEAT_INTERVAL_SECONDS
    )
    return hb, interval


async def _with_heartbeats(
    stage: str,
    operation: Callable[[], _T],
    *,
    on_cancel: Callable[[], None] | None = None,
) -> _T:
    """Run a synchronous port outside the event loop and heartbeat until it returns."""

    heartbeat_fn, interval = _active_heartbeat()
    heartbeat_fn(stage, "started")
    task = asyncio.create_task(asyncio.to_thread(operation))
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=interval)
            if task in done:
                result = task.result()
                if activity.is_cancelled():
                    raise asyncio.CancelledError
                heartbeat_fn, _ = _active_heartbeat()
                heartbeat_fn(stage, "completed")
                return result
            heartbeat_fn, interval = _active_heartbeat()
            heartbeat_fn(stage, "running")
    except asyncio.CancelledError:
        if on_cancel is not None:
            on_cancel()
        # A thread cannot be cancelled by cancelling its asyncio waiter. Keep
        # the activity alive until the adapter has stopped, or cleanup/a new
        # writer could race a commit or encoder still running after 10 seconds.
        while not task.done():
            _, interval = _active_heartbeat()
            try:
                await asyncio.wait({task}, timeout=interval)
            except asyncio.CancelledError:
                continue
            heartbeat_fn, _ = _active_heartbeat()
            heartbeat_fn(stage, "cancelling")
        with suppress(Exception, asyncio.CancelledError):
            task.result()
        raise


async def _invoke(
    stage: str,
    operation: Callable[[], _T],
    *,
    on_cancel: Callable[[], None] | None = None,
) -> _T:
    try:
        act_mod = sys.modules.get("hc_data_platform.workflow.activities")
        with_hb = getattr(act_mod, "_with_heartbeats", _with_heartbeats) if act_mod is not None else _with_heartbeats
        return await with_hb(stage, operation, on_cancel=on_cancel)
    except ApplicationError:
        WORKFLOW_FAILURES.labels(
            workflow_kind=stage,
            error_code="APPLICATION_ERROR",
        ).inc()
        raise
    except ProblemException as exc:
        details = exc.problem
        raise ApplicationError(
            details.detail,
            details.model_dump(mode="json"),
            type=details.code,
            non_retryable=not details.retryable,
        ) from exc

    except (WorkflowPortNotConfigured, SourceCacheLimitExceeded) as exc:
        raise ApplicationError(str(exc), type=exc.code, non_retryable=True) from exc
    except AutomaticAnnotationBlocked as exc:
        raise ApplicationError(
            str(exc),
            type=exc.code,
            non_retryable=False,
        ) from exc
    except MaintenanceContractError as exc:
        raise ApplicationError(
            "The environment is read-only for maintenance.",
            type=exc.code,
            non_retryable=False,
        ) from exc
    except CatalogError as exc:
        raise ApplicationError(
            str(exc),
            type=exc.code,
            non_retryable=isinstance(exc, (CatalogConflictError, SchemaIncompatibleError)),
        ) from exc
    except PackageChangedDuringValidation as exc:
        raise ApplicationError(
            str(exc), type="EPISODE_PACKAGE_CHANGED_DURING_VALIDATION", non_retryable=False
        ) from exc
    except (KeyError, TypeError, ValidationError, ValueError) as exc:
        raise ApplicationError(
            str(exc),
            type="VALIDATION_FAILED",
            non_retryable=True,
        ) from exc


