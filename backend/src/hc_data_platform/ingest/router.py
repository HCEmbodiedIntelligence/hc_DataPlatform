from __future__ import annotations

from functools import lru_cache
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response

from hc_data_platform.core.context import current_request_context, select_request_scope
from hc_data_platform.core.errors import problem
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.scope import ScopeGuard

from .device_facts import DeviceCaptureFactService, InMemoryDeviceCaptureFactRepository
from .models import DeviceCaptureFact, DeviceCaptureFactRequest

router = APIRouter(prefix="/api/v1", tags=["ingest"])
_configured_device_facts: DeviceCaptureFactService | None = None


def require_auth_context(request: Request) -> AuthContext:
    """Consume the AuthContext installed by BE-02 authentication middleware."""

    auth = getattr(request.state, "auth_context", None)
    if auth is None:
        auth = getattr(request.state, "auth", None)
    if not isinstance(auth, AuthContext):
        raise problem(
            status=401,
            code="AUTH_CONTEXT_REQUIRED",
            title="Authentication required",
            detail="A verified authentication context is required.",
        )
    return auth


Auth = Annotated[AuthContext, Depends(require_auth_context)]


@lru_cache(maxsize=1)
def get_device_capture_facts() -> DeviceCaptureFactService:
    if _configured_device_facts is not None:
        return _configured_device_facts
    return DeviceCaptureFactService(InMemoryDeviceCaptureFactRepository())


def configure_device_capture_facts(service: DeviceCaptureFactService | None) -> None:
    global _configured_device_facts
    _configured_device_facts = service
    get_device_capture_facts.cache_clear()


def _no_store(response: Response) -> None:
    """Keep tenant-scoped upload facts out of browser and intermediary caches."""

    response.headers["Cache-Control"] = "no-store"


@router.post(
    "/projects/{project_id}/regions/{region_code}/device-capture-facts",
    response_model=DeviceCaptureFact,
)
def record_device_capture_fact(
    project_id: str,
    region_code: str,
    command: DeviceCaptureFactRequest,
    response: Response,
    auth: Auth,
) -> DeviceCaptureFact:
    _no_store(response)
    _authorize(auth, project_id, region_code)
    organization_id = current_request_context().organization_id
    if organization_id is None:
        raise problem(
            status=403,
            code="ORGANIZATION_SCOPE_REQUIRED",
            title="Organization scope required",
            detail="Device capture facts require an exact organization scope.",
        )
    ScopeGuard.require(auth, project_id, region_code, organization_id)
    select_request_scope(project_id, region_code, organization_id=organization_id)
    return get_device_capture_facts().record(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        region_code=region_code,
        request=command,
    )


def _authorize(
    auth: AuthContext,
    project_id: str,
    region_code: str,
    *,
    task_id: str | None = None,
    listing: bool = False,
) -> None:
    org = current_request_context().organization_id
    ScopeGuard.require(auth, project_id, region_code, org)
    action = "upload.manage"
    if task_id:
        action = auth.resource_action(action, (task_id,), project_id, org)
    elif listing and auth.has_capability("role.collector", project_id, org):
        action = "role.collector"
    auth.require_capability(action, project_id, org)
    select_request_scope(project_id, region_code, organization_id=org)
