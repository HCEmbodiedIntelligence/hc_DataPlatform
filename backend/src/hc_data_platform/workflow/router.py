from __future__ import annotations

import inspect
import os
from collections.abc import Awaitable
from functools import lru_cache
from typing import Annotated, TypeVar, cast

from fastapi import APIRouter, Header

from hc_data_platform.core.config import get_settings
from hc_data_platform.core.errors import problem
from hc_data_platform.data_sources.models import DataSourceAsyncJob
from hc_data_platform.data_sources.router import get_data_source_service
from hc_data_platform.dataset_registry.models import DatasetPageAsyncJob
from hc_data_platform.dataset_registry.router import get_dataset_page_service
from hc_data_platform.security.http import VerifiedAuth, authorize_scope

from .models import JobListV1, JobRecord, JobStatus
from .names import EXPORT_WORKFLOW
from .service import InMemoryWorkflowLauncher, TemporalWorkflowLauncher
from .worker import DEFAULT_TASK_QUEUE

router = APIRouter(prefix="/api/v1", tags=["jobs"])
_T = TypeVar("_T")
_JOB_READ_CAPABILITIES = (
    "dashboard.read",
    "upload.read",
    "ingest_source.read",
    "dataset.read",
    "dataset_version.read",
    "annotation_task.read",
    "export.read",
)


def _authorize_job_read(auth: VerifiedAuth, project_id: str) -> None:
    for capability in _JOB_READ_CAPABILITIES:
        if auth.has_capability(capability, project_id):
            authorize_scope(auth, project_id, capability)
            return
    auth.require_capability(_JOB_READ_CAPABILITIES[0], project_id)


@lru_cache(maxsize=1)
def get_launcher() -> InMemoryWorkflowLauncher | TemporalWorkflowLauncher:
    settings = get_settings()
    configured_backend = os.getenv("HC_WORKFLOW_BACKEND")
    backend = configured_backend or (
        "temporal" if settings.runtime_backend == "production" else "memory"
    )
    if backend.lower() == "temporal":
        return TemporalWorkflowLauncher(
            settings.temporal_target,
            namespace=os.getenv("HC_TEMPORAL_NAMESPACE", "default"),
            task_queue=os.getenv("HC_TEMPORAL_TASK_QUEUE", DEFAULT_TASK_QUEUE),
        )
    return InMemoryWorkflowLauncher()


async def _resolve(value: _T | Awaitable[_T]) -> _T:
    if inspect.isawaitable(value):
        return await cast(Awaitable[_T], value)
    return value


def _without_export_locators(job: JobRecord) -> JobRecord:
    """Project export jobs without their stored physical locator or prior grant."""

    if job.job_type != EXPORT_WORKFLOW or job.result is None:
        return job
    from hc_data_platform.workflow.internal.publication_contracts import ExportJobResultV1

    # Only the public result belongs on this API. Retry selections can contain
    # an entire frozen manifest and worker-only storage locators.
    raw_export = job.result.get("export")
    safe = {}
    if isinstance(raw_export, dict):
        safe["export"] = {k: raw_export[k] for k in ExportJobResultV1.model_fields if k in raw_export}
    return job.model_copy(update={"result": safe})


@router.get("/jobs", response_model=JobListV1)
async def list_jobs(
    auth: VerifiedAuth,
    project_id: str | None = None,
    status: JobStatus | None = None,
) -> JobListV1:
    selected_project = project_id
    if selected_project is not None:
        _authorize_job_read(auth, selected_project)
    elif not auth.is_platform_admin:
        if len(auth.project_ids) != 1:
            raise problem(
                status=400,
                code="PROJECT_SCOPE_REQUIRED",
                title="Project scope required",
                detail="Select project_id when the access token has zero or multiple projects.",
            )
        selected_project = next(iter(auth.project_ids))
        _authorize_job_read(auth, selected_project)
    result = get_launcher().list(project_id=selected_project, status=status)
    page = await _resolve(result)
    visible = tuple(
        _without_export_locators(job)
        for job in page.items
        if job.job_type != EXPORT_WORKFLOW or auth.has_capability("export.read", job.project_id)
    )
    return JobListV1(items=visible, total=len(visible))


@router.get("/jobs/{job_id}", response_model=JobRecord | DataSourceAsyncJob | DatasetPageAsyncJob)
async def get_job(
    job_id: str,
    auth: VerifiedAuth,
    organization_id: Annotated[str | None, Header(alias="X-Organization-Id")] = None,
    project_id: Annotated[str | None, Header(alias="X-Project-Id")] = None,
    region_code: Annotated[str | None, Header(alias="X-Region-Code")] = None,
) -> JobRecord | DataSourceAsyncJob | DatasetPageAsyncJob:
    data_source_job = get_data_source_service().get_connection_test_async_job(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        job_id=job_id,
    )
    if data_source_job is not None:
        return data_source_job
    dataset_page_job = get_dataset_page_service().get_async_job(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        job_id=job_id,
    )
    if dataset_page_job is not None:
        return dataset_page_job
    job = await _resolve(get_launcher().get(job_id))
    if job.job_type == EXPORT_WORKFLOW:
        authorize_scope(auth, job.project_id, "export.read")
    else:
        _authorize_job_read(auth, job.project_id)
    return _without_export_locators(job)


@router.post("/jobs/{job_id}:cancel", response_model=JobRecord)
async def cancel_job(job_id: str, auth: VerifiedAuth) -> JobRecord:
    job = await _resolve(get_launcher().get(job_id))
    capability = "export.create" if job.job_type == EXPORT_WORKFLOW else "access.manage"
    authorize_scope(auth, job.project_id, capability)
    return _without_export_locators(await _resolve(get_launcher().cancel(job_id)))
