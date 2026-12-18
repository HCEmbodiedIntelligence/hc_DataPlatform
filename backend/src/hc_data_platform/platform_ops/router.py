"""Authenticated platform instance and maintenance-operation boundaries."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Path, Query, Request, Response

from hc_data_platform.core.errors import problem
from hc_data_platform.security.capabilities import (
    CAPABILITY_PLATFORM_ADMIN,
    CAPABILITY_PLATFORM_MAINTENANCE_VERIFY,
    CAPABILITY_PLATFORM_OPERATIONS_READ,
    CAPABILITY_PLATFORM_RELEASE_OPERATE,
)
from hc_data_platform.security.http import VerifiedAuth

from .audit import PlatformAuditIntegrity, PlatformAuditPage
from .logs import (
    PlatformLogPage,
    PlatformLogQueryError,
    RuntimeLogService,
    RuntimeLogSeverity,
    SafeCorrelation,
    SafeEventCode,
)
from .overview import PlatformOperationsOverview
from .releases import (
    ReleaseApprovalRequest,
    ReleaseHistoryPage,
    ReleasePreflightRequest,
    ReleaseRun,
    ReleaseTransitionRequest,
)

from .router_config import config_router
from .router_maintenance import maintenance_router
from .router_support import (
    MaintenanceAuditDependency,
    ObjectStoreConfigServiceDependency,
    PlatformAuditServiceDependency,
    PlatformLogServiceDependency,
    PlatformOperationsOverviewDependency,
    ReleaseServiceDependency,
    _AUTHENTICATION_RESPONSE,
    _CAPABILITY_RESPONSE,
    _READ_CAPABILITY_POLICY,
    _append_platform_audit,
    _object_store_config_action,
    _operations_read_capability,
    _request_id,
    _problem_response,
    _release_action,
    _require_exact_with_audit,
)

router = APIRouter(prefix="/api/v1/platform", tags=["platform-operations"])


@router.get(
    "/releases",
    operation_id="listPlatformReleaseHistory",
    response_model=ReleaseHistoryPage,
    responses={401: _AUTHENTICATION_RESPONSE, 403: _CAPABILITY_RESPONSE},
    openapi_extra={"x-hc-platform-capability-policy": _READ_CAPABILITY_POLICY},
)
def list_platform_release_history(
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    service: ReleaseServiceDependency,
    audit_sink: MaintenanceAuditDependency,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> ReleaseHistoryPage:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_ADMIN,
        CAPABILITY_PLATFORM_OPERATIONS_READ,
        request=request,
        audit_sink=audit_sink,
        action="platform.release.history.list",
        resource_id="release-history",
    )
    response.headers["Cache-Control"] = "private, no-store"
    return service.history(limit=limit)


@router.post(
    "/releases:preflight",
    operation_id="preflightPlatformRelease",
    response_model=ReleaseRun,
    responses={
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
        409: _problem_response(
            "The release failed signature, compatibility, or platform preflight."
        ),
        503: _problem_response("Release-feed trust is not configured."),
    },
    openapi_extra={
        "x-hc-platform-capability-policy": {
            "mode": "one-exact",
            "capabilities": [CAPABILITY_PLATFORM_RELEASE_OPERATE],
        }
    },
)
def preflight_platform_release(
    body: ReleasePreflightRequest,
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    service: ReleaseServiceDependency,
    audit_sink: MaintenanceAuditDependency,
) -> ReleaseRun:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_RELEASE_OPERATE,
        request=request,
        audit_sink=audit_sink,
        action="platform.release.preflight",
        resource_id=body.target_release_id,
    )
    result = _release_action(
        lambda: service.preflight(
            body,
            actor_id=auth.subject_id,
            request_id=_request_id(request),
        )
    )
    response.headers["Cache-Control"] = "private, no-store"
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.release.preflight.passed",
        resource_type="platform_release",
        resource_id=result.release_id,
        outcome="SUCCEEDED",
        safe_details={"status": result.state, "state_version": result.state_version},
    )
    return result


@router.post(
    "/releases/{release_id}:approve",
    operation_id="approvePlatformRelease",
    response_model=ReleaseRun,
    responses={
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
        404: _problem_response("The release was not found."),
        409: _problem_response("The approval is stale, self-approved, or in the wrong state."),
    },
    openapi_extra={
        "x-hc-platform-capability-policy": {
            "mode": "one-exact",
            "capabilities": [CAPABILITY_PLATFORM_RELEASE_OPERATE],
        }
    },
)
def approve_platform_release(
    body: ReleaseApprovalRequest,
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    service: ReleaseServiceDependency,
    audit_sink: MaintenanceAuditDependency,
    release_id: Annotated[
        str,
        Path(pattern=r"^platform-v[A-Za-z0-9][A-Za-z0-9._-]{0,119}$"),
    ],
) -> ReleaseRun:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_RELEASE_OPERATE,
        request=request,
        audit_sink=audit_sink,
        action="platform.release.approve",
        resource_id=release_id,
    )
    result = _release_action(
        lambda: service.approve(
            release_id,
            body,
            actor_id=auth.subject_id,
            request_id=_request_id(request),
        )
    )
    response.headers["Cache-Control"] = "private, no-store"
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.release.approved",
        resource_type="platform_release",
        resource_id=result.release_id,
        outcome="SUCCEEDED",
        safe_details={"status": result.state, "state_version": result.state_version},
    )
    return result


@router.post(
    "/releases/{release_id}:transition",
    operation_id="transitionPlatformRelease",
    response_model=ReleaseRun,
    responses={
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
        404: _problem_response("The release was not found."),
        409: _problem_response("The controller transition is stale or invalid."),
    },
    openapi_extra={
        "x-hc-platform-capability-policy": {
            "mode": "one-exact",
            "capabilities": [CAPABILITY_PLATFORM_RELEASE_OPERATE],
        }
    },
)
def transition_platform_release(
    body: ReleaseTransitionRequest,
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    service: ReleaseServiceDependency,
    audit_sink: MaintenanceAuditDependency,
    release_id: Annotated[
        str,
        Path(pattern=r"^platform-v[A-Za-z0-9][A-Za-z0-9._-]{0,119}$"),
    ],
) -> ReleaseRun:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_RELEASE_OPERATE,
        request=request,
        audit_sink=audit_sink,
        action="platform.release.transition",
        resource_id=release_id,
    )
    result = _release_action(
        lambda: service.transition(
            release_id,
            body,
            actor_id=auth.subject_id,
            request_id=_request_id(request),
        )
    )
    response.headers["Cache-Control"] = "private, no-store"
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.release.transitioned",
        resource_type="platform_release",
        resource_id=result.release_id,
        outcome="SUCCEEDED",
        safe_details={"status": result.state, "state_version": result.state_version},
    )
    return result


@router.get(
    "/audit/events",
    operation_id="listPlatformAuditEvents",
    response_model=PlatformAuditPage,
    responses={401: _AUTHENTICATION_RESPONSE, 403: _CAPABILITY_RESPONSE},
    openapi_extra={"x-hc-platform-capability-policy": _READ_CAPABILITY_POLICY},
)
def list_platform_audit_events(
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    service: PlatformAuditServiceDependency,
    audit_sink: MaintenanceAuditDependency,
    occurred_from: Annotated[datetime | None, Query()] = None,
    occurred_to: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=16_384)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> PlatformAuditPage:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_ADMIN,
        CAPABILITY_PLATFORM_OPERATIONS_READ,
        request=request,
        audit_sink=audit_sink,
        action="platform.audit.events.list",
        resource_id="platform-audit",
    )
    response.headers["Cache-Control"] = "private, no-store"
    return service.list_events(
        auth=auth,
        request_id=_request_id(request),
        occurred_from=occurred_from,
        occurred_to=occurred_to,
        cursor=cursor,
        limit=limit,
    )


@router.get(
    "/audit/integrity",
    operation_id="verifyPlatformAuditIntegrity",
    response_model=PlatformAuditIntegrity,
    responses={401: _AUTHENTICATION_RESPONSE, 403: _CAPABILITY_RESPONSE},
    openapi_extra={
        "x-hc-platform-capability-policy": {
            "mode": "one-exact",
            "capabilities": [CAPABILITY_PLATFORM_MAINTENANCE_VERIFY],
        }
    },
)
def verify_platform_audit_integrity(
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    service: PlatformAuditServiceDependency,
    audit_sink: MaintenanceAuditDependency,
) -> PlatformAuditIntegrity:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_MAINTENANCE_VERIFY,
        request=request,
        audit_sink=audit_sink,
        action="platform.audit.integrity.verify",
        resource_id="platform-audit",
    )
    response.headers["Cache-Control"] = "private, no-store"
    return service.verify_integrity(auth=auth, request_id=_request_id(request))


@router.get(
    "/audit/events:export",
    operation_id="exportPlatformAuditEvents",
    response_class=Response,
    responses={
        200: {
            "description": "Capability-controlled redacted NDJSON export.",
            "content": {"application/x-ndjson": {"schema": {"type": "string"}}},
        },
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
        409: _problem_response("The platform audit integrity chain failed verification."),
        422: _problem_response("The requested export window is too large."),
    },
    openapi_extra={
        "x-hc-platform-capability-policy": {
            "mode": "one-exact",
            "capabilities": [CAPABILITY_PLATFORM_MAINTENANCE_VERIFY],
        }
    },
)
def export_platform_audit_events(
    request: Request,
    auth: VerifiedAuth,
    service: PlatformAuditServiceDependency,
    audit_sink: MaintenanceAuditDependency,
    occurred_from: Annotated[datetime | None, Query()] = None,
    occurred_to: Annotated[datetime | None, Query()] = None,
) -> Response:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_MAINTENANCE_VERIFY,
        request=request,
        audit_sink=audit_sink,
        action="platform.audit.events.export",
        resource_id="platform-audit",
    )
    exported = service.export(
        auth=auth,
        request_id=_request_id(request),
        occurred_from=occurred_from,
        occurred_to=occurred_to,
    )
    return Response(
        content=exported.payload,
        media_type=exported.media_type,
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'attachment; filename="{exported.filename}"',
            "X-Audit-Event-Count": str(exported.event_count),
        },
    )


@router.get(
    "/overview",
    operation_id="getPlatformOperationsOverview",
    response_model=PlatformOperationsOverview,
    responses={
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
    },
    openapi_extra={"x-hc-platform-capability-policy": _READ_CAPABILITY_POLICY},
)
def get_platform_operations_overview(
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    service: PlatformOperationsOverviewDependency,
    audit_sink: MaintenanceAuditDependency,
) -> PlatformOperationsOverview:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_ADMIN,
        CAPABILITY_PLATFORM_OPERATIONS_READ,
        request=request,
        audit_sink=audit_sink,
        action="platform.operations.overview",
        resource_id="current-environment",
    )
    result = service.overview()
    response.headers["Cache-Control"] = "private, no-store"
    capability = _operations_read_capability(auth)
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.operations.overview.read",
        resource_type="platform_operations_overview",
        resource_id="current-environment",
        outcome="SUCCEEDED",
        safe_details={
            "capability_key": capability,
            "status": result.upgrade_preflight.status,
        },
    )
    return result


@router.get(
    "/logs",
    operation_id="queryPlatformRuntimeLogs",
    response_model=PlatformLogPage,
    responses={
        401: _AUTHENTICATION_RESPONSE,
        403: _CAPABILITY_RESPONSE,
        422: _problem_response("The runtime-log query is invalid."),
        502: _problem_response("The central runtime-log backend violated its fixed contract."),
        503: _problem_response("Central runtime-log search is temporarily unavailable."),
    },
    openapi_extra={"x-hc-platform-capability-policy": _READ_CAPABILITY_POLICY},
)
def query_platform_runtime_logs(
    request: Request,
    response: Response,
    auth: VerifiedAuth,
    service_dependency: PlatformLogServiceDependency,
    audit_sink: MaintenanceAuditDependency,
    occurred_from: Annotated[datetime, Query()],
    occurred_to: Annotated[datetime, Query()],
    service: Annotated[RuntimeLogService | None, Query()] = None,
    severity: Annotated[RuntimeLogSeverity | None, Query()] = None,
    event_code: Annotated[SafeEventCode | None, Query()] = None,
    request_id: Annotated[SafeCorrelation | None, Query()] = None,
    operation_id: Annotated[SafeCorrelation | None, Query()] = None,
    workflow_id: Annotated[SafeCorrelation | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> PlatformLogPage:
    _require_exact_with_audit(
        auth,
        CAPABILITY_PLATFORM_ADMIN,
        CAPABILITY_PLATFORM_OPERATIONS_READ,
        request=request,
        audit_sink=audit_sink,
        action="platform.logs.query",
        resource_id="central-runtime-logs",
    )
    try:
        result = service_dependency.query(
            occurred_from=occurred_from,
            occurred_to=occurred_to,
            service=service,
            severity=severity,
            event_code=event_code,
            request_id=request_id,
            operation_id=operation_id,
            workflow_id=workflow_id,
            limit=limit,
        )
    except PlatformLogQueryError as exc:
        _append_platform_audit(
            audit_sink,
            request=request,
            auth=auth,
            action="platform.logs.query",
            resource_type="platform_runtime_logs",
            resource_id="central-runtime-logs",
            outcome="FAILED",
            safe_details={"reason_code": exc.code},
        )
        status = 502 if exc.code == "PLATFORM_LOG_BACKEND_CONTRACT_INVALID" else 503
        if exc.code in {"PLATFORM_LOG_TIME_WINDOW_INVALID", "PLATFORM_LOG_LIMIT_INVALID"}:
            status = 422
        raise problem(
            status=status,
            code=exc.code,
            title="运行日志查询失败",
            detail=(
                "运行日志查询时间范围或参数无效，请调整筛选条件后重试。"
                if status == 422
                else "集中运行日志服务暂不可用或未配置，请稍后重试或联系管理员检查日志服务。"
            ),
            retryable=exc.retryable,
        ) from exc
    response.headers["Cache-Control"] = "private, no-store"
    capability = _operations_read_capability(auth)
    _append_platform_audit(
        audit_sink,
        request=request,
        auth=auth,
        action="platform.logs.queried",
        resource_type="platform_runtime_logs",
        resource_id="central-runtime-logs",
        outcome="SUCCEEDED",
        safe_details={"capability_key": capability, "event_count": result.count},
    )
    return result



router.include_router(config_router)
router.include_router(maintenance_router)

__all__ = [
    "ObjectStoreConfigServiceDependency",
    "_object_store_config_action",
    "router",
]
