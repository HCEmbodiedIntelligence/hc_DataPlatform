"""Shared dependencies, request models, capability guards, and audit helpers for platform_ops."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, TypeVar
from uuid import UUID

from fastapi import Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from hc_data_platform.core.config import Settings
from hc_data_platform.core.errors import ProblemException, problem
from hc_data_platform.platform_control.maintenance_contract import (
    MaintenanceContractError,
    MaintenanceState,
)
from hc_data_platform.platform_ops.backup_catalog import (
    BackupCatalogRepository,
)
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.capabilities import (
    CAPABILITY_PLATFORM_ADMIN,
    CAPABILITY_PLATFORM_BREAK_GLASS,
    CAPABILITY_PLATFORM_MAINTENANCE_OPERATE,
    CAPABILITY_PLATFORM_MAINTENANCE_VERIFY,
    CAPABILITY_PLATFORM_OPERATIONS_READ,
    CAPABILITY_PLATFORM_RELEASE_OPERATE,
)
from hc_data_platform.security.http import VerifiedAuth

from .audit import PlatformAuditService
from .instances import PlatformInstanceService
from .logs import (
    PlatformLogService,
)
from .maintenance import (
    MaintenanceOperation,
    MaintenanceWriteGate,
    OperationKind,
    PlanDigest,
    PlatformAuditContext,
    PlatformAuditEvent,
    PlatformAuditOutcome,
    PostgresMaintenanceRepository,
)
from .object_store_config import (
    ObjectStoreConfigurationError,
    ObjectStoreConfigurationService,
)
from .overview import PlatformOperationsOverviewService
from .projects import (
    PlatformProjectError,
    PlatformProjectService,
)
from .releases import (
    ReleaseOperationError,
    ReleaseService,
)
from .runtime_config import (
    RuntimeConfigError,
    RuntimeConfigService,
)


_T = TypeVar("_T")


def _state_dep(attr: str, expected: type[_T], message: str) -> Callable[[Request], _T]:
    def _dependency(request: Request) -> _T:
        value = getattr(request.app.state, attr, None)
        if not isinstance(value, expected):
            raise RuntimeError(message)
        return value

    return _dependency


def _protocol_state_dep(attr: str, required_method: str, message: str) -> Callable[[Request], Any]:
    def _dependency(request: Request) -> Any:
        value = getattr(request.app.state, attr, None)
        if value is None or not callable(getattr(value, required_method, None)):
            raise RuntimeError(message)
        return value

    return _dependency


InstanceServiceDependency = Annotated[
    PlatformInstanceService,
    Depends(
        _state_dep(
            "platform_instance_service",
            PlatformInstanceService,
            "platform instance service is not initialized",
        )
    ),
]
RuntimeConfigServiceDependency = Annotated[
    RuntimeConfigService,
    Depends(
        _state_dep(
            "runtime_config_service",
            RuntimeConfigService,
            "runtime configuration service is not initialized",
        )
    ),
]
ObjectStoreConfigServiceDependency = Annotated[
    ObjectStoreConfigurationService,
    Depends(
        _state_dep(
            "object_store_config_service",
            ObjectStoreConfigurationService,
            "object-store configuration service is not initialized",
        )
    ),
]
PlatformProjectServiceDependency = Annotated[
    PlatformProjectService,
    Depends(
        _state_dep(
            "platform_project_service",
            PlatformProjectService,
            "platform project service is not initialized",
        )
    ),
]
PlatformAuditServiceDependency = Annotated[
    PlatformAuditService,
    Depends(
        _state_dep(
            "platform_audit_service",
            PlatformAuditService,
            "platform audit service is not initialized",
        )
    ),
]
PlatformLogServiceDependency = Annotated[
    PlatformLogService,
    Depends(
        _state_dep(
            "platform_log_service",
            PlatformLogService,
            "platform log service is not initialized",
        )
    ),
]
PlatformOperationsOverviewDependency = Annotated[
    PlatformOperationsOverviewService,
    Depends(
        _state_dep(
            "platform_operations_overview_service",
            PlatformOperationsOverviewService,
            "platform operations overview service is not initialized",
        )
    ),
]
ReleaseServiceDependency = Annotated[
    ReleaseService,
    Depends(
        _state_dep(
            "release_service",
            ReleaseService,
            "platform release service is not initialized",
        )
    ),
]
BackupCatalogRepositoryDependency = Annotated[
    BackupCatalogRepository,
    Depends(
        _protocol_state_dep(
            "backup_catalog_repository",
            "list_page",
            "backup catalog repository is not initialized",
        )
    ),
]


class _StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MaintenanceOperationRequest(_StrictRequest):
    operation_id: str = Field(min_length=1, max_length=128)
    operation_kind: OperationKind
    plan_digest: PlanDigest


class MaintenanceOwnerRequest(_StrictRequest):
    owner_instance_id: UUID


class MaintenanceLeaseRequest(MaintenanceOwnerRequest):
    fencing_token: int = Field(gt=0)


class MaintenanceTransitionRequest(MaintenanceLeaseRequest):
    expected_state: MaintenanceState
    expected_state_version: int = Field(ge=0)
    next_state: MaintenanceState
    manual_approval_id: str | None = Field(default=None, min_length=1, max_length=255)


class MaintenanceReconciliationRequest(MaintenanceLeaseRequest):
    expected_state_version: int = Field(ge=0)


MaintenanceRepositoryDependency = Annotated[
    PostgresMaintenanceRepository,
    Depends(
        _state_dep(
            "maintenance_write_gate",
            PostgresMaintenanceRepository,
            "PostgreSQL maintenance repository is not initialized",
        )
    ),
]
SettingsDependency = Annotated[
    Settings,
    Depends(_state_dep("settings", Settings, "application settings are not initialized")),
]
MaintenanceAuditDependency = Annotated[
    MaintenanceWriteGate,
    Depends(
        _protocol_state_dep(
            "maintenance_write_gate",
            "append_platform_audit",
            "platform operations audit sink is not initialized",
        )
    ),
]

_COMMAND_CAPABILITIES = (
    CAPABILITY_PLATFORM_MAINTENANCE_OPERATE,
    CAPABILITY_PLATFORM_RELEASE_OPERATE,
    CAPABILITY_PLATFORM_MAINTENANCE_VERIFY,
    CAPABILITY_PLATFORM_BREAK_GLASS,
)
_READ_CAPABILITY_POLICY = {
    "mode": "any-exact",
    "capabilities": [
        CAPABILITY_PLATFORM_ADMIN,
        CAPABILITY_PLATFORM_OPERATIONS_READ,
    ],
}
_OPERATION_CAPABILITY_POLICY = {
    "mode": "operation-kind-exact",
    "mapping": {
        "BACKUP": CAPABILITY_PLATFORM_MAINTENANCE_OPERATE,
        "OTHER": CAPABILITY_PLATFORM_MAINTENANCE_OPERATE,
        "MIGRATION": CAPABILITY_PLATFORM_RELEASE_OPERATE,
        "RELEASE": CAPABILITY_PLATFORM_RELEASE_OPERATE,
        "RESTORE": CAPABILITY_PLATFORM_BREAK_GLASS,
    },
}
_TRANSITION_CAPABILITY_POLICY = {
    **_OPERATION_CAPABILITY_POLICY,
    "break_glass_when": [
        "current_state=FAILED_READ_ONLY",
        "next_state=SUCCEEDED",
    ],
}


def _problem_response(description: str) -> dict[str, object]:
    return {
        "description": description,
        "content": {
            "application/problem+json": {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}
        },
    }


_AUTHENTICATION_RESPONSE = _problem_response("A verified Bearer session is required.")
_CAPABILITY_RESPONSE = _problem_response("An exact platform capability is required.")
_NOT_FOUND_RESPONSE = _problem_response(
    "The operation was not found in the configured environment."
)
_CONFLICT_RESPONSE = _problem_response(
    "The command conflicts with the current owner, lease, token, or state."
)
_RUNTIME_CONFIG_CONFLICT_RESPONSE = _problem_response(
    "The expected runtime configuration revision is stale."
)


def _operations_read_capability(auth: AuthContext) -> str:
    return (
        CAPABILITY_PLATFORM_ADMIN
        if auth.has_exact_platform_capability(CAPABILITY_PLATFORM_ADMIN)
        else CAPABILITY_PLATFORM_OPERATIONS_READ
    )


_E = TypeVar("_E", bound=Exception)


def _run_problem_action(
    action: Callable[[], _T],
    error_type: type[_E],
    describe: Callable[[_E], tuple[int, str, str, str, bool]],
) -> _T:
    try:
        return action()
    except error_type as exc:
        status, code, title, detail, retryable = describe(exc)
        raise problem(
            status=status, code=code, title=title, detail=detail, retryable=retryable
        ) from exc


def _release_action(action: Callable[[], _T]) -> _T:
    statuses = {"RELEASE_NOT_FOUND": 404, "RELEASE_FEED_TRUST_NOT_CONFIGURED": 503}
    return _run_problem_action(
        action,
        ReleaseOperationError,
        lambda exc: (
            statuses.get(exc.code, 409),
            exc.code,
            "Release operation rejected",
            "The release operation did not pass its fail-closed contract.",
            False,
        ),
    )


def _operation_capability(operation_kind: OperationKind) -> str:
    if operation_kind in {"RELEASE", "MIGRATION"}:
        return CAPABILITY_PLATFORM_RELEASE_OPERATE
    if operation_kind == "RESTORE":
        return CAPABILITY_PLATFORM_BREAK_GLASS
    return CAPABILITY_PLATFORM_MAINTENANCE_OPERATE


def _authorized_operation_action(
    auth: AuthContext,
    operation: MaintenanceOperation,
    *,
    request: Request,
    audit_sink: MaintenanceWriteGate,
    action_name: str,
    action: Callable[[str], _T],
) -> _T:
    capability = _operation_capability(operation.operation_kind)
    _require_exact_with_audit(
        auth,
        capability,
        request=request,
        audit_sink=audit_sink,
        action=action_name,
        resource_id=operation.operation_id,
    )
    return action(capability)


def _authorized_transition(
    auth: AuthContext,
    operation: MaintenanceOperation,
    body: MaintenanceTransitionRequest,
    *,
    request: Request,
    audit_sink: MaintenanceWriteGate,
    action: Callable[[str], _T],
) -> _T:
    if (
        operation.state is MaintenanceState.FAILED_READ_ONLY
        or body.next_state is MaintenanceState.SUCCEEDED
    ):
        capability = CAPABILITY_PLATFORM_BREAK_GLASS
    else:
        capability = _operation_capability(operation.operation_kind)
    _require_exact_with_audit(
        auth,
        capability,
        request=request,
        audit_sink=audit_sink,
        action="platform.maintenance.transition",
        resource_id=operation.operation_id,
    )
    return action(capability)


def _request_id(request: Request) -> str:
    request_id = getattr(request.state, "request_id", None)
    return request_id if isinstance(request_id, str) and request_id else "request-unavailable"


def _audit_context(
    request: Request,
    auth: AuthContext,
    capability_key: str,
) -> PlatformAuditContext:
    return PlatformAuditContext(
        actor_id=auth.subject_id,
        request_id=_request_id(request),
        capability_key=capability_key,
    )


def _append_platform_audit(
    sink: MaintenanceWriteGate,
    *,
    request: Request,
    auth: AuthContext,
    action: str,
    resource_type: str,
    resource_id: str,
    outcome: PlatformAuditOutcome,
    safe_details: dict[str, object],
) -> None:
    sink.append_platform_audit(
        PlatformAuditEvent(
            actor_id=auth.subject_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            request_id=_request_id(request),
            outcome=outcome,
            safe_details=safe_details,
        )
    )


def _require_exact_with_audit(
    auth: AuthContext,
    *capabilities: str,
    request: Request,
    audit_sink: MaintenanceWriteGate,
    action: str,
    resource_id: str,
) -> None:
    try:
        auth.require_exact_platform_capability(*capabilities)
    except ProblemException:
        _append_platform_audit(
            audit_sink,
            request=request,
            auth=auth,
            action=action,
            resource_type="platform_operation_authorization",
            resource_id=resource_id,
            outcome="DENIED",
            safe_details={"reason_code": "PLATFORM_CAPABILITY_REQUIRED"},
        )
        raise


def _maintenance_action(
    action: Callable[[], _T],
    *,
    on_failure: Callable[[str], None] | None = None,
) -> _T:
    try:
        return action()
    except MaintenanceContractError as exc:
        if on_failure is not None:
            on_failure(exc.code)
        status = (
            404
            if exc.code
            in {
                "PLATFORM_MAINTENANCE_NOT_FOUND",
                "PLATFORM_MAINTENANCE_ENVIRONMENT_NOT_FOUND",
            }
            else 503
            if exc.code == "PLATFORM_MAINTENANCE"
            else 409
        )
        if status == 404:
            title = "Maintenance operation not found"
            detail = "The maintenance operation was not found in this environment."
        elif status == 503:
            title = "Platform maintenance"
            detail = "The environment is read-only for maintenance."
        else:
            title = "Maintenance conflict"
            detail = "The maintenance command does not match the current operation state."
        raise problem(
            status=status,
            code=exc.code,
            title=title,
            detail=detail,
            retryable=status in {409, 503},
            retry_after_seconds=10 if status == 503 else None,
        ) from exc


def _configured_maintenance_action(
    repository: PostgresMaintenanceRepository,
    settings: Settings,
    operation_id: str,
    action: Callable[[MaintenanceOperation], _T],
    *,
    on_failure: Callable[[str], None] | None = None,
) -> _T:
    def run() -> _T:
        operation = repository.get_operation(operation_id)
        if operation.environment_id != settings.platform_environment_id:
            raise MaintenanceContractError(
                "PLATFORM_MAINTENANCE_NOT_FOUND",
                "the maintenance operation does not exist in this environment",
            )
        return action(operation)

    return _maintenance_action(run, on_failure=on_failure)


def _append_failed_audit(
    sink: MaintenanceWriteGate,
    *,
    request: Request,
    auth: AuthContext,
    action: str,
    operation_id: str,
    error_code: str,
) -> None:
    _append_platform_audit(
        sink,
        request=request,
        auth=auth,
        action=action,
        resource_type="maintenance_operation",
        resource_id=operation_id,
        outcome="FAILED",
        safe_details={"error_code": error_code},
    )


_RUNTIME_CONFIG_PROBLEMS: dict[str, tuple[int, str, str]] = {
    "PLATFORM_RUNTIME_CONFIG_REVISION_NOT_FOUND": (
        404,
        "Runtime configuration revision not found",
        "The target runtime configuration revision does not exist.",
    ),
    "PLATFORM_RUNTIME_CONFIG_REVISION_CONFLICT": (
        409,
        "Runtime configuration conflict",
        "The expected runtime configuration revision is stale.",
    ),
}


def _runtime_config_action(action: Callable[[], _T]) -> _T:
    def _describe(exc: RuntimeConfigError) -> tuple[int, str, str, str, bool]:
        status, title, detail = _RUNTIME_CONFIG_PROBLEMS.get(
            exc.code,
            (
                422,
                "Runtime configuration rejected",
                "The runtime configuration command violates the allowlisted schema.",
            ),
        )
        return status, exc.code, title, detail, status == 409

    return _run_problem_action(action, RuntimeConfigError, _describe)


def _platform_project_action(action: Callable[[], _T]) -> _T:
    def _describe(exc: PlatformProjectError) -> tuple[int, str, str, str, bool]:
        if exc.code == "PLATFORM_ORGANIZATION_NOT_FOUND":
            return (
                404,
                exc.code,
                "Platform organization not found",
                "The selected organization does not exist.",
                False,
            )
        return (
            409,
            exc.code,
            "Platform directory entry already exists",
            "The organization or project directory entry already exists.",
            False,
        )

    return _run_problem_action(action, PlatformProjectError, _describe)


def _object_store_config_action(action: Callable[[], _T]) -> _T:
    def _describe(exc: ObjectStoreConfigurationError) -> tuple[int, str, str, str, bool]:
        if exc.code == "PLATFORM_OBJECT_STORE_CONFIG_REVISION_CONFLICT":
            return (
                409,
                exc.code,
                "Object-store configuration conflict",
                "The expected object-store configuration revision is stale.",
                True,
            )
        return (
            422,
            exc.code,
            "Object-store configuration rejected",
            "Complete credentials are required for the first configuration.",
            False,
        )

    return _run_problem_action(action, ObjectStoreConfigurationError, _describe)


_MAINTENANCE_COMMAND_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: _AUTHENTICATION_RESPONSE,
    403: _CAPABILITY_RESPONSE,
    404: _NOT_FOUND_RESPONSE,
    409: _CONFLICT_RESPONSE,
}


def _execute_maintenance_command(
    *,
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    repository: PostgresMaintenanceRepository,
    settings: Settings,
    operation_id: str,
    action_name: str,
    capabilities: tuple[str, ...],
    execute: Callable[[MaintenanceOperation], MaintenanceOperation],
) -> MaintenanceOperation:
    _require_exact_with_audit(
        auth,
        *capabilities,
        request=request,
        audit_sink=repository,
        action=action_name,
        resource_id=operation_id,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return _configured_maintenance_action(
        repository,
        settings,
        operation_id,
        execute,
        on_failure=lambda error_code: _append_failed_audit(
            repository,
            request=request,
            auth=auth,
            action=action_name,
            operation_id=operation_id,
            error_code=error_code,
        ),
    )


