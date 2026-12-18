"""Platform organization, project directory, object-store, and runtime-config routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Path, Query, Request, Response

from hc_data_platform.core.errors import ProblemException
from hc_data_platform.security.capabilities import (
    CAPABILITY_PLATFORM_ADMIN,
    CAPABILITY_PLATFORM_OPERATIONS_READ,
    CAPABILITY_PLATFORM_RELEASE_OPERATE,
)
from hc_data_platform.security.http import VerifiedAuth

from .object_store_config import (
    ObjectStoreConfigurationStatus,
    ObjectStoreConfigurationUpdate,
    ObjectStoreLocationStatus,
)
from .projects import (
    PlatformOrganization,
    PlatformOrganizationCreate,
    PlatformOrganizationPage,
    PlatformProject,
    PlatformProjectCreate,
    PlatformProjectPage,
)
from .runtime_config import (
    RuntimeConfigHistoryPage,
    RuntimeConfigPublishRequest,
    RuntimeConfigRollbackRequest,
    RuntimeConfigSnapshot,
)

from .router_support import (
    MaintenanceAuditDependency,
    ObjectStoreConfigServiceDependency,
    PlatformProjectServiceDependency,
    RuntimeConfigServiceDependency,
    _AUTHENTICATION_RESPONSE,
    _CAPABILITY_RESPONSE,
    _READ_CAPABILITY_POLICY,
    _RUNTIME_CONFIG_CONFLICT_RESPONSE,
    _append_platform_audit,
    _object_store_config_action,
    _operations_read_capability,
    _platform_project_action,
    _request_id,
    _problem_response,
    _require_exact_with_audit,
    _runtime_config_action,
)

config_router = APIRouter()


@config_router.get(
    "/organizations",
    operation_id="listPlatformOrganizations",
    response_model=PlatformOrganizationPage,
    responses={401: _AUTHENTICATION_RESPONSE, 403: _CAPABILITY_RESPONSE},
    openapi_extra={
        "x-hc-platform-capability-policy": {
            "mode": "one-exact",
            "capabilities": [CAPABILITY_PLATFORM_ADMIN],
        }
    },
)
def list_platform_organizations(
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    service: PlatformProjectServiceDependency,
    audit_sink: MaintenanceAuditDependency,
) -> PlatformOrganizationPage:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_ADMIN,
        request=request,
        audit_sink=audit_sink,
        action="platform.organizations.list",
        resource_id="organization-directory",
    )
    result = service.list_organizations()
    response.headers["Cache-Control"] = "private, no-store"
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.organizations.listed",
        resource_type="platform_organization_directory",
        resource_id="organization-directory",
        outcome="SUCCEEDED",
        safe_details={"count": result.count},
    )
    return result


@config_router.post(
    "/organizations",
    operation_id="createPlatformOrganization",
    response_model=PlatformOrganization,
    status_code=201,
    responses={
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
        409: _problem_response("The organization already exists."),
    },
    openapi_extra={
        "x-hc-platform-capability-policy": {
            "mode": "one-exact",
            "capabilities": [CAPABILITY_PLATFORM_ADMIN],
        }
    },
)
def create_platform_organization(
    request: Request,
    body: PlatformOrganizationCreate,
    response: Response,
    auth: VerifiedAuth,
    service: PlatformProjectServiceDependency,
    audit_sink: MaintenanceAuditDependency,
) -> PlatformOrganization:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_ADMIN,
        request=request,
        audit_sink=audit_sink,
        action="platform.organization.create",
        resource_id=body.organization_id,
    )
    try:
        result = _platform_project_action(lambda: service.create_organization(body))
    except ProblemException as exc:
        _append_platform_audit(
            audit_sink,
            request=request,
            auth=auth,
            action="platform.organization.create",
            resource_type="platform_organization",
            resource_id=body.organization_id,
            outcome="FAILED",
            safe_details={"error_code": exc.problem.code},
        )
        raise
    response.headers["Cache-Control"] = "private, no-store"
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.organization.created",
        resource_type="platform_organization",
        resource_id=result.organization_id,
        outcome="SUCCEEDED",
        safe_details={"organization_id": result.organization_id},
    )
    return result


@config_router.get(
    "/projects",
    operation_id="listPlatformProjects",
    response_model=PlatformProjectPage,
    responses={401: _AUTHENTICATION_RESPONSE, 403: _CAPABILITY_RESPONSE},
    openapi_extra={
        "x-hc-platform-capability-policy": {
            "mode": "one-exact",
            "capabilities": [CAPABILITY_PLATFORM_ADMIN],
        }
    },
)
def list_platform_projects(
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    service: PlatformProjectServiceDependency,
    audit_sink: MaintenanceAuditDependency,
) -> PlatformProjectPage:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_ADMIN,
        request=request,
        audit_sink=audit_sink,
        action="platform.projects.list",
        resource_id="project-directory",
    )
    result = service.list_projects()
    response.headers["Cache-Control"] = "private, no-store"
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.projects.listed",
        resource_type="platform_project_directory",
        resource_id="project-directory",
        outcome="SUCCEEDED",
        safe_details={"count": result.count},
    )
    return result


@config_router.post(
    "/projects",
    operation_id="createPlatformProject",
    response_model=PlatformProject,
    status_code=201,
    responses={
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
        404: _problem_response("The selected organization does not exist."),
        409: _problem_response("The organization project already exists."),
    },
    openapi_extra={
        "x-hc-platform-capability-policy": {
            "mode": "one-exact",
            "capabilities": [CAPABILITY_PLATFORM_ADMIN],
        }
    },
)
def create_platform_project(
    request: Request,
    body: PlatformProjectCreate,
    response: Response,
    auth: VerifiedAuth,
    service: PlatformProjectServiceDependency,
    audit_sink: MaintenanceAuditDependency,
) -> PlatformProject:
    resource_id = f"{body.organization_id}:{body.project_id}"
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_ADMIN,
        request=request,
        audit_sink=audit_sink,
        action="platform.project.create",
        resource_id=resource_id,
    )
    try:
        result = _platform_project_action(lambda: service.create_project(body))
    except ProblemException as exc:
        _append_platform_audit(
            audit_sink,
            request=request,
            auth=auth,
            action="platform.project.create",
            resource_type="platform_project",
            resource_id=resource_id,
            outcome="FAILED",
            safe_details={"error_code": exc.problem.code},
        )
        raise
    response.headers["Cache-Control"] = "private, no-store"
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.project.created",
        resource_type="platform_project",
        resource_id=resource_id,
        outcome="SUCCEEDED",
        safe_details={
            "organization_id": result.organization_id,
            "project_id": result.project_id,
        },
    )
    return result


@config_router.get(
    "/object-store-location",
    operation_id="getPlatformObjectStoreLocation",
    response_model=ObjectStoreLocationStatus,
    responses={401: _AUTHENTICATION_RESPONSE},
)
def get_object_store_location(
    response: Response,
    auth: VerifiedAuth,
    service: ObjectStoreConfigServiceDependency,
    organization_id: str | None = None,
) -> ObjectStoreLocationStatus:
    if service.settings.object_store_owner_organization_id:
        if not organization_id or (
            not auth.is_platform_admin and organization_id not in auth.organization_ids
        ):
            return ObjectStoreLocationStatus(
                configured=False, provider="oss", public_endpoint="", region=""
            )
        service=service.for_organization(organization_id)
    response.headers["Cache-Control"] = "private, no-store"
    return service.location()


@config_router.get(
    "/object-store-config",
    operation_id="getPlatformObjectStoreConfig",
    response_model=ObjectStoreConfigurationStatus,
    responses={401: _AUTHENTICATION_RESPONSE, 403: _CAPABILITY_RESPONSE},
    openapi_extra={
        "x-hc-platform-capability-policy": {
            "mode": "one-exact",
            "capabilities": [CAPABILITY_PLATFORM_ADMIN],
        }
    },
)
def get_object_store_config(
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    service: ObjectStoreConfigServiceDependency,
    audit_sink: MaintenanceAuditDependency,
    saved: bool = False,
) -> ObjectStoreConfigurationStatus:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_ADMIN,
        request=request,
        audit_sink=audit_sink,
        action="platform.object_store_config.read",
        resource_id="current-environment",
    )
    if service.settings.object_store_owner_organization_id:
        service=service.for_organization(service.settings.object_store_owner_organization_id)
    result = service.saved() if saved else service.current()
    response.headers["Cache-Control"] = "private, no-store"
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.object_store_config.read",
        resource_type="platform_object_store_config",
        resource_id=str(result.revision),
        outcome="SUCCEEDED",
        safe_details={
            "revision": result.revision,
            "configured": result.configured,
            "source": result.source,
        },
    )
    return result


@config_router.put(
    "/object-store-config",
    operation_id="updatePlatformObjectStoreConfig",
    response_model=ObjectStoreConfigurationStatus,
    responses={
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
        409: _problem_response("The expected object-store configuration revision is stale."),
        422: _problem_response("The object-store configuration is incomplete or invalid."),
    },
    openapi_extra={
        "x-hc-platform-capability-policy": {
            "mode": "one-exact",
            "capabilities": [CAPABILITY_PLATFORM_ADMIN],
        }
    },
)
def update_object_store_config(
    request: Request,
    body: ObjectStoreConfigurationUpdate,
    response: Response,
    auth: VerifiedAuth,
    service: ObjectStoreConfigServiceDependency,
    audit_sink: MaintenanceAuditDependency,
) -> ObjectStoreConfigurationStatus:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_ADMIN,
        request=request,
        audit_sink=audit_sink,
        action="platform.object_store_config.update",
        resource_id=str(body.expected_revision + 1),
    )
    try:
        if service.settings.object_store_owner_organization_id:
            service=service.for_organization(service.settings.object_store_owner_organization_id)
        result = _object_store_config_action(
            lambda: service.save(
                body,
                actor_id=auth.subject_id,
                request_id=_request_id(request),
            )
        )
    except ProblemException as exc:
        _append_platform_audit(
            audit_sink,
            request=request,
            auth=auth,
            action="platform.object_store_config.update",
            resource_type="platform_object_store_config",
            resource_id=str(body.expected_revision + 1),
            outcome="FAILED",
            safe_details={"error_code": exc.problem.code},
        )
        raise
    response.headers["Cache-Control"] = "private, no-store"
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.object_store_config.updated",
        resource_type="platform_object_store_config",
        resource_id=str(result.revision),
        outcome="SUCCEEDED",
        safe_details={
            "revision": result.revision,
            "provider": result.provider,
            "activation_required": result.activation_required,
        },
    )
    return result


@config_router.get(
    "/runtime-config",
    operation_id="getPlatformRuntimeConfig",
    response_model=RuntimeConfigSnapshot,
    responses={
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
    },
    openapi_extra={"x-hc-platform-capability-policy": _READ_CAPABILITY_POLICY},
)
def get_runtime_config(
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    service: RuntimeConfigServiceDependency,
    audit_sink: MaintenanceAuditDependency,
) -> RuntimeConfigSnapshot:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_ADMIN,
        CAPABILITY_PLATFORM_OPERATIONS_READ,
        request=request,
        audit_sink=audit_sink,
        action="platform.runtime_config.read",
        resource_id="current-environment",
    )
    result = service.current()
    response.headers["Cache-Control"] = "private, no-store"
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.runtime_config.read",
        resource_type="platform_runtime_config_revision",
        resource_id=str(result.revision),
        outcome="SUCCEEDED",
        safe_details={
            "capability_key": _operations_read_capability(auth),
            "revision": result.revision,
            "schema_version": result.schema_version,
        },
    )
    return result


@config_router.get(
    "/runtime-config/revisions",
    operation_id="listPlatformRuntimeConfigRevisions",
    response_model=RuntimeConfigHistoryPage,
    responses={
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
    },
    openapi_extra={"x-hc-platform-capability-policy": _READ_CAPABILITY_POLICY},
)
def list_runtime_config_revisions(
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    service: RuntimeConfigServiceDependency,
    audit_sink: MaintenanceAuditDependency,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> RuntimeConfigHistoryPage:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_ADMIN,
        CAPABILITY_PLATFORM_OPERATIONS_READ,
        request=request,
        audit_sink=audit_sink,
        action="platform.runtime_config.history",
        resource_id="current-environment",
    )
    result = service.history(limit=limit)
    response.headers["Cache-Control"] = "private, no-store"
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.runtime_config.history",
        resource_type="platform_runtime_config_revision",
        resource_id="current-environment",
        outcome="SUCCEEDED",
        safe_details={
            "capability_key": _operations_read_capability(auth),
            "count": result.count,
        },
    )
    return result


@config_router.post(
    "/runtime-config/revisions",
    operation_id="publishPlatformRuntimeConfigRevision",
    response_model=RuntimeConfigSnapshot,
    status_code=201,
    responses={
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
        409: _RUNTIME_CONFIG_CONFLICT_RESPONSE,
        422: _problem_response("The runtime configuration command is not allowlisted."),
    },
    openapi_extra={
        "x-hc-platform-capability-policy": {
            "mode": "one-exact",
            "capabilities": [CAPABILITY_PLATFORM_RELEASE_OPERATE],
        }
    },
)
def publish_runtime_config_revision(
    request: Request,
    body: RuntimeConfigPublishRequest,
    response: Response,
    auth: VerifiedAuth,
    service: RuntimeConfigServiceDependency,
    audit_sink: MaintenanceAuditDependency,
) -> RuntimeConfigSnapshot:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_RELEASE_OPERATE,
        request=request,
        audit_sink=audit_sink,
        action="platform.runtime_config.publish",
        resource_id=str(body.expected_revision + 1),
    )
    try:
        result = _runtime_config_action(
            lambda: service.publish(
                expected_revision=body.expected_revision,
                schema_version=body.schema_version,
                patch=body.values,
                actor_id=auth.subject_id,
                reason=body.reason,
                request_id=_request_id(request),
            )
        )
    except ProblemException as exc:
        _append_platform_audit(
            audit_sink,
            request=request,
            auth=auth,
            action="platform.runtime_config.publish",
            resource_type="platform_runtime_config_revision",
            resource_id=str(body.expected_revision + 1),
            outcome="FAILED",
            safe_details={"error_code": exc.problem.code},
        )
        raise
    response.headers["Cache-Control"] = "private, no-store"
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.runtime_config.published",
        resource_type="platform_runtime_config_revision",
        resource_id=str(result.revision),
        outcome="SUCCEEDED",
        safe_details={
            "capability_key": CAPABILITY_PLATFORM_RELEASE_OPERATE,
            "previous_revision": body.expected_revision,
            "revision": result.revision,
            "schema_version": result.schema_version,
            "environment_id": service.environment_id,
            "reason_recorded": True,
            "changed_keys": sorted(body.values),
        },
    )
    return result


@config_router.post(
    "/runtime-config/revisions/{target_revision}:rollback",
    operation_id="rollbackPlatformRuntimeConfigRevision",
    response_model=RuntimeConfigSnapshot,
    status_code=201,
    responses={
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
        404: _problem_response("The target runtime configuration revision was not found."),
        409: _RUNTIME_CONFIG_CONFLICT_RESPONSE,
        422: _problem_response("The runtime configuration command is invalid."),
    },
    openapi_extra={
        "x-hc-platform-capability-policy": {
            "mode": "one-exact",
            "capabilities": [CAPABILITY_PLATFORM_RELEASE_OPERATE],
        }
    },
)
def rollback_runtime_config_revision(
    request: Request,
    body: RuntimeConfigRollbackRequest,
    response: Response,
    auth: VerifiedAuth,
    service: RuntimeConfigServiceDependency,
    audit_sink: MaintenanceAuditDependency,
    target_revision: Annotated[int, Path(ge=0)],
) -> RuntimeConfigSnapshot:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_RELEASE_OPERATE,
        request=request,
        audit_sink=audit_sink,
        action="platform.runtime_config.rollback",
        resource_id=str(target_revision),
    )
    try:
        result = _runtime_config_action(
            lambda: service.rollback(
                target_revision=target_revision,
                expected_revision=body.expected_revision,
                actor_id=auth.subject_id,
                reason=body.reason,
                request_id=_request_id(request),
            )
        )
    except ProblemException as exc:
        _append_platform_audit(
            audit_sink,
            request=request,
            auth=auth,
            action="platform.runtime_config.rollback",
            resource_type="platform_runtime_config_revision",
            resource_id=str(target_revision),
            outcome="FAILED",
            safe_details={"error_code": exc.problem.code},
        )
        raise
    response.headers["Cache-Control"] = "private, no-store"
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.runtime_config.rolled_back",
        resource_type="platform_runtime_config_revision",
        resource_id=str(result.revision),
        outcome="SUCCEEDED",
        safe_details={
            "capability_key": CAPABILITY_PLATFORM_RELEASE_OPERATE,
            "previous_revision": body.expected_revision,
            "revision": result.revision,
            "target_revision": target_revision,
            "environment_id": service.environment_id,
            "reason_recorded": True,
        },
    )
    return result


