"""Platform instances, backup catalog, and maintenance operation routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Request, Response

from hc_data_platform.core.errors import problem
from hc_data_platform.platform_control.maintenance_contract import (
    MaintenanceCommandV1,
)
from hc_data_platform.platform_ops.backup_catalog import (
    BackupCatalogError,
    BackupCatalogPage,
    CatalogStatus,
)
from hc_data_platform.security.capabilities import (
    CAPABILITY_PLATFORM_ADMIN,
    CAPABILITY_PLATFORM_BREAK_GLASS,
    CAPABILITY_PLATFORM_MAINTENANCE_VERIFY,
    CAPABILITY_PLATFORM_OPERATIONS_READ,
)
from hc_data_platform.security.http import VerifiedAuth

from .instances import InstanceRole, PlatformInstancePage
from .maintenance import (
    MaintenanceOperation,
)

from .router_support import (
    BackupCatalogRepositoryDependency,
    InstanceServiceDependency,
    MaintenanceAuditDependency,
    MaintenanceLeaseRequest,
    MaintenanceOperationRequest,
    MaintenanceOwnerRequest,
    MaintenanceReconciliationRequest,
    MaintenanceRepositoryDependency,
    MaintenanceTransitionRequest,
    SettingsDependency,
    _AUTHENTICATION_RESPONSE,
    _CAPABILITY_RESPONSE,
    _CONFLICT_RESPONSE,
    _MAINTENANCE_COMMAND_RESPONSES,
    _NOT_FOUND_RESPONSE,
    _READ_CAPABILITY_POLICY,
    _append_failed_audit,
    _append_platform_audit,
    _authorized_transition,
    _configured_maintenance_action,
    _execute_maintenance_command,
    _operations_read_capability,
    _COMMAND_CAPABILITIES,
    _OPERATION_CAPABILITY_POLICY,
    _TRANSITION_CAPABILITY_POLICY,
    _audit_context,
    _authorized_operation_action,
    _maintenance_action,
    _operation_capability,
    _problem_response,
    _require_exact_with_audit,
)

maintenance_router = APIRouter()


@maintenance_router.get(
    "/instances",
    operation_id="listPlatformInstances",
    response_model=PlatformInstancePage,
    responses={
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
    },
    openapi_extra={"x-hc-platform-capability-policy": _READ_CAPABILITY_POLICY},
)
def list_platform_instances(
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    service: InstanceServiceDependency,
    audit_sink: MaintenanceAuditDependency,
    stale: bool | None = None,
    role: Annotated[InstanceRole | None, Query()] = None,
) -> PlatformInstancePage:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_ADMIN,
        CAPABILITY_PLATFORM_OPERATIONS_READ,
        request=request,
        audit_sink=audit_sink,
        action="platform.instances.list",
        resource_id="current-environment",
    )
    response.headers["Cache-Control"] = "private, no-store"
    result = service.list_instances(stale=stale, role=role)
    capability = _operations_read_capability(auth)
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.instances.listed",
        resource_type="platform_instance_directory",
        resource_id="current-environment",
        outcome="SUCCEEDED",
        safe_details={"capability_key": capability},
    )
    return result


@maintenance_router.get(
    "/backups",
    operation_id="listPlatformBackups",
    response_model=BackupCatalogPage,
    responses={
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
        422: _problem_response("The backup catalog query is invalid."),
    },
    openapi_extra={"x-hc-platform-capability-policy": _READ_CAPABILITY_POLICY},
)
def list_platform_backups(
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    repository: BackupCatalogRepositoryDependency,
    settings: SettingsDependency,
    audit_sink: MaintenanceAuditDependency,
    status: Annotated[CatalogStatus | None, Query()] = None,
    cursor: Annotated[str | None, Query(max_length=1024)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> BackupCatalogPage:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_ADMIN,
        CAPABILITY_PLATFORM_OPERATIONS_READ,
        request=request,
        audit_sink=audit_sink,
        action="platform.backups.list",
        resource_id="current-environment",
    )
    try:
        result = repository.list_page(
            source_environment_id=settings.platform_environment_id,
            status=status,
            cursor=cursor,
            limit=limit,
        )
    except BackupCatalogError as exc:
        raise problem(
            status=422,
            code=exc.code,
            title="Backup catalog query invalid",
            detail="The backup catalog cursor or filter is invalid.",
            retryable=False,
        ) from exc
    response.headers["Cache-Control"] = "private, no-store"
    capability = _operations_read_capability(auth)
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.backups.listed",
        resource_type="platform_backup_catalog",
        resource_id="current-environment",
        outcome="SUCCEEDED",
        safe_details={
            "capability_key": capability,
            "count": result.count,
            "status_filter": status,
        },
    )
    return result


@maintenance_router.post(
    "/maintenance-operations",
    operation_id="requestPlatformMaintenanceOperation",
    response_model=MaintenanceOperation,
    status_code=201,
    responses={
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
        409: _CONFLICT_RESPONSE,
    },
    openapi_extra={"x-hc-platform-capability-policy": _OPERATION_CAPABILITY_POLICY},
)
def request_maintenance_operation(
    request: Request,
    body: MaintenanceOperationRequest,
    response: Response,
    auth: VerifiedAuth,
    repository: MaintenanceRepositoryDependency,
    settings: SettingsDependency,
) -> MaintenanceOperation:
    capability = _operation_capability(body.operation_kind)
    _require_exact_with_audit(
        auth,
        capability,
        request=request,
        audit_sink=repository,
        action="platform.maintenance.request",
        resource_id=body.operation_id,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return _maintenance_action(
        lambda: repository.request_operation(
            operation_id=body.operation_id,
            environment_id=settings.platform_environment_id,
            operation_kind=body.operation_kind,
            plan_digest=body.plan_digest,
            requested_by=auth.subject_id,
            audit=_audit_context(
                request,
                auth,
                capability,
            ),
        ),
        on_failure=lambda error_code: _append_failed_audit(
            repository,
            request=request,
            auth=auth,
            action="platform.maintenance.request",
            operation_id=body.operation_id,
            error_code=error_code,
        ),
    )


@maintenance_router.get(
    "/maintenance-operations/{operation_id}",
    operation_id="getPlatformMaintenanceOperation",
    response_model=MaintenanceOperation,
    responses={
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
        404: _NOT_FOUND_RESPONSE,
    },
    openapi_extra={"x-hc-platform-capability-policy": _READ_CAPABILITY_POLICY},
)
def get_maintenance_operation(
    request: Request,
    operation_id: str,
    response: Response,
    auth: VerifiedAuth,
    repository: MaintenanceRepositoryDependency,
    settings: SettingsDependency,
    audit_sink: MaintenanceAuditDependency,
) -> MaintenanceOperation:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_ADMIN,
        CAPABILITY_PLATFORM_OPERATIONS_READ,
        request=request,
        audit_sink=audit_sink,
        action="platform.maintenance.read",
        resource_id=operation_id,
    )
    response.headers["Cache-Control"] = "private, no-store"
    operation = _configured_maintenance_action(
        repository,
        settings,
        operation_id,
        lambda operation: operation,
        on_failure=lambda error_code: _append_failed_audit(
            audit_sink,
            request=request,
            auth=auth,
            action="platform.maintenance.read",
            operation_id=operation_id,
            error_code=error_code,
        ),
    )
    capability = _operations_read_capability(auth)
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.maintenance.read",
        resource_type="maintenance_operation",
        resource_id=operation.operation_id,
        outcome="SUCCEEDED",
        safe_details={"capability_key": capability},
    )
    return operation


@maintenance_router.post(
    "/maintenance-operations/{operation_id}:acquire",
    operation_id="acquirePlatformMaintenanceOperation",
    response_model=MaintenanceOperation,
    responses=_MAINTENANCE_COMMAND_RESPONSES,
    openapi_extra={"x-hc-platform-capability-policy": _OPERATION_CAPABILITY_POLICY},
)
def acquire_maintenance_operation(
    request: Request,
    operation_id: str,
    body: MaintenanceOwnerRequest,
    response: Response,
    auth: VerifiedAuth,
    repository: MaintenanceRepositoryDependency,
    settings: SettingsDependency,
) -> MaintenanceOperation:
    return _execute_maintenance_command(
        request=request,
        response=response,
        auth=auth,
        repository=repository,
        settings=settings,
        operation_id=operation_id,
        action_name="platform.maintenance.acquire",
        capabilities=_COMMAND_CAPABILITIES,
        execute=lambda operation: _authorized_operation_action(
            auth,
            operation,
            request=request,
            audit_sink=repository,
            action_name="platform.maintenance.acquire",
            action=lambda capability: repository.acquire(
                operation_id,
                owner_instance_id=body.owner_instance_id,
                audit=_audit_context(request, auth, capability),
            ),
        ),
    )


@maintenance_router.post(
    "/maintenance-operations/{operation_id}:renew",
    operation_id="renewPlatformMaintenanceOperation",
    response_model=MaintenanceOperation,
    responses=_MAINTENANCE_COMMAND_RESPONSES,
    openapi_extra={"x-hc-platform-capability-policy": _OPERATION_CAPABILITY_POLICY},
)
def renew_maintenance_operation(
    request: Request,
    operation_id: str,
    body: MaintenanceLeaseRequest,
    response: Response,
    auth: VerifiedAuth,
    repository: MaintenanceRepositoryDependency,
    settings: SettingsDependency,
) -> MaintenanceOperation:
    return _execute_maintenance_command(
        request=request,
        response=response,
        auth=auth,
        repository=repository,
        settings=settings,
        operation_id=operation_id,
        action_name="platform.maintenance.renew",
        capabilities=_COMMAND_CAPABILITIES,
        execute=lambda operation: _authorized_operation_action(
            auth,
            operation,
            request=request,
            audit_sink=repository,
            action_name="platform.maintenance.renew",
            action=lambda capability: repository.renew(
                operation_id,
                owner_instance_id=body.owner_instance_id,
                fencing_token=body.fencing_token,
                audit=_audit_context(request, auth, capability),
            ),
        ),
    )


@maintenance_router.post(
    "/maintenance-operations/{operation_id}:takeover",
    operation_id="takeoverPlatformMaintenanceOperation",
    response_model=MaintenanceOperation,
    responses=_MAINTENANCE_COMMAND_RESPONSES,
    openapi_extra={
        "x-hc-platform-capability-policy": {
            "mode": "one-exact",
            "capabilities": [CAPABILITY_PLATFORM_BREAK_GLASS],
        }
    },
)
def takeover_maintenance_operation(
    request: Request,
    operation_id: str,
    body: MaintenanceOwnerRequest,
    response: Response,
    auth: VerifiedAuth,
    repository: MaintenanceRepositoryDependency,
    settings: SettingsDependency,
) -> MaintenanceOperation:
    return _execute_maintenance_command(
        request=request,
        response=response,
        auth=auth,
        repository=repository,
        settings=settings,
        operation_id=operation_id,
        action_name="platform.maintenance.takeover",
        capabilities=(CAPABILITY_PLATFORM_BREAK_GLASS,),
        execute=lambda _: repository.takeover(
            operation_id,
            new_owner_instance_id=body.owner_instance_id,
            audit=_audit_context(request, auth, CAPABILITY_PLATFORM_BREAK_GLASS),
        ),
    )


@maintenance_router.post(
    "/maintenance-operations/{operation_id}:transition",
    operation_id="transitionPlatformMaintenanceOperation",
    response_model=MaintenanceOperation,
    responses=_MAINTENANCE_COMMAND_RESPONSES,
    openapi_extra={"x-hc-platform-capability-policy": _TRANSITION_CAPABILITY_POLICY},
)
def transition_maintenance_operation(
    request: Request,
    operation_id: str,
    body: MaintenanceTransitionRequest,
    response: Response,
    auth: VerifiedAuth,
    repository: MaintenanceRepositoryDependency,
    settings: SettingsDependency,
) -> MaintenanceOperation:
    command = MaintenanceCommandV1(
        operation_id=operation_id,
        environment_id=settings.platform_environment_id,
        owner_instance_id=str(body.owner_instance_id),
        fencing_token=body.fencing_token,
        expected_state=body.expected_state,
        expected_state_version=body.expected_state_version,
        next_state=body.next_state,
        manual_approval_id=body.manual_approval_id,
    )
    return _execute_maintenance_command(
        request=request,
        response=response,
        auth=auth,
        repository=repository,
        settings=settings,
        operation_id=operation_id,
        action_name="platform.maintenance.transition",
        capabilities=_COMMAND_CAPABILITIES,
        execute=lambda operation: _authorized_transition(
            auth,
            operation,
            body,
            request=request,
            audit_sink=repository,
            action=lambda capability: repository.transition(
                command,
                audit=_audit_context(request, auth, capability),
            ),
        ),
    )


@maintenance_router.post(
    "/maintenance-operations/{operation_id}:reconcile",
    operation_id="reconcilePlatformMaintenanceOperation",
    response_model=MaintenanceOperation,
    responses=_MAINTENANCE_COMMAND_RESPONSES,
    openapi_extra={
        "x-hc-platform-capability-policy": {
            "mode": "one-exact",
            "capabilities": [CAPABILITY_PLATFORM_MAINTENANCE_VERIFY],
        }
    },
)
def reconcile_maintenance_operation(
    request: Request,
    operation_id: str,
    body: MaintenanceReconciliationRequest,
    response: Response,
    auth: VerifiedAuth,
    repository: MaintenanceRepositoryDependency,
    settings: SettingsDependency,
) -> MaintenanceOperation:
    return _execute_maintenance_command(
        request=request,
        response=response,
        auth=auth,
        repository=repository,
        settings=settings,
        operation_id=operation_id,
        action_name="platform.maintenance.reconcile",
        capabilities=(CAPABILITY_PLATFORM_MAINTENANCE_VERIFY,),
        execute=lambda _: repository.mark_reconciliation_passed(
            operation_id,
            owner_instance_id=body.owner_instance_id,
            fencing_token=body.fencing_token,
            expected_state_version=body.expected_state_version,
            audit=_audit_context(
                request,
                auth,
                CAPABILITY_PLATFORM_MAINTENANCE_VERIFY,
            ),
        ),
    )
