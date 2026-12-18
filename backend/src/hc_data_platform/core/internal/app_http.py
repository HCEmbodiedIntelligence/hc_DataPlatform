"""HTTP middlewares, exception handlers, and health/metrics routes."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response

from hc_data_platform.platform_control.maintenance_contract import MaintenanceContractError
from hc_data_platform.platform_ops.maintenance import MaintenanceWriteGate, WriterPermitRenewer
from hc_data_platform.security.access_service import AccessService
from hc_data_platform.security.auth import JwtVerifier

from ..config import Settings
from ..context import (
    bind_request_context,
    bind_session_mutations_allowed,
    bind_writer_permit,
    bind_writer_permit_retention,
    current_writer_permit_retention_seconds,
    reset_request_context,
    reset_session_mutations_allowed,
    reset_writer_permit,
    reset_writer_permit_retention,
)
from ..error_messages import (
    SAFE_NOT_READY_DETAIL,
    SAFE_NOT_READY_TITLE,
    SAFE_VALIDATION_DETAIL,
    SAFE_VALIDATION_TITLE,
    safe_http_status_detail,
    safe_http_status_title,
)
from ..errors import ProblemDetails, ProblemException
from ..etag import preserve_strong_etag
from ..health import ReadinessProbe, check_readiness
from ..observability import HTTP_REQUEST_DURATION, HTTP_REQUESTS
from ..structured_logging import (
    LogCorrelation,
    bind_log_correlation,
    log_event,
    reset_log_correlation,
)
from .app_auth import _authenticate_request, _request_context, _request_context_from_state
from .app_problems import (
    _SAFE_HTTP_HEADERS,
    PublicReadinessReport,
    _is_declared_feature_unavailable,
    _is_maintenance_control,
    _log_security_failure,
    _maintenance_problem_response,
    _problem_response,
    _request_id,
    _requires_writer_permit,
    _safe_metrics_payload,
    _safe_problem,
    _safe_retry_after_seconds,
    _safe_route_locator,
    _safe_validation_errors,
    _server_problem,
    _uses_opaque_access_token,
)

logger = logging.getLogger("hc_data_platform.core.app")


def register_http_handlers(
    app: FastAPI,
    *,
    resolved_settings: Settings,
    probes: dict[str, ReadinessProbe],
    verifier: JwtVerifier,
    resolved_access_service: AccessService,
    resolved_maintenance_write_gate: MaintenanceWriteGate,
    maintenance_fencing_enabled: bool,
) -> None:
    declared_feature_unavailable_marker = object()

    @app.middleware("http")
    async def request_context_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        request_id = _request_id(request)
        request.state.request_id = request_id
        request.state.auth_context = None
        request.state._declared_feature_unavailable_marker = None
        writer_permit = None
        writer_token = None
        writer_retention_token = None
        writer_renewer = None
        writer_permit_retained = False
        session_mutation_token = None
        request_context_token = None
        try:
            command_requires_permit = _requires_writer_permit(request)
            opaque_session = _uses_opaque_access_token(request)
            session_write_may_run = opaque_session and not _is_maintenance_control(request)
            if maintenance_fencing_enabled and (command_requires_permit or session_write_may_run):
                try:
                    writer_permit = await run_in_threadpool(
                        resolved_maintenance_write_gate.issue_writer_permit,
                        environment_id=resolved_settings.platform_environment_id,
                        writer_id=request_id,
                        writer_kind="api_command",
                    )
                except MaintenanceContractError:
                    if command_requires_permit:
                        return _maintenance_problem_response(request_id=request_id)
            if writer_permit is not None:
                writer_token = bind_writer_permit(writer_permit.permit_id)
                writer_retention_token = bind_writer_permit_retention()
                if command_requires_permit:
                    writer_renewer = WriterPermitRenewer(
                        resolved_maintenance_write_gate, writer_permit.permit_id
                    )
                    writer_renewer.start()
            if opaque_session:
                session_mutation_token = bind_session_mutations_allowed(
                    writer_permit is not None or not maintenance_fencing_enabled
                )
            try:
                auth = await run_in_threadpool(
                    _authenticate_request, request, verifier, resolved_access_service
                )
                context = _request_context(request, request_id=request_id, auth=auth)
                if auth and (auth.is_platform_admin or auth.service_identity):
                    org, project = context.organization_id, context.project_id
                    segments = request.url.path.strip("/").split("/")
                    if segments[:3] == ["api", "v1", "organizations"] and len(segments) >= 4:
                        org = segments[3]
                        if len(segments) >= 6 and segments[4] == "projects":
                            project = segments[5]
                    if org:
                        await run_in_threadpool(resolved_access_service.assert_directory_active, org, project)
            except MaintenanceContractError:
                return _maintenance_problem_response(request_id=request_id)
            except ProblemException as exc:
                if exc.problem.status >= 500:
                    _log_security_failure(
                        request,
                        request_id=request_id,
                        error_code="INTERNAL_SERVER_ERROR",
                        exception_type="ProblemException",
                    )
                problem = exc.problem.model_copy(
                    update={
                        "request_id": request_id,
                        "instance": None,
                    }
                )
                auth_failure_response = _problem_response(problem)
                if problem.status == 401:
                    auth_failure_response.headers["WWW-Authenticate"] = "Bearer"
                return auth_failure_response
            except Exception:
                _log_security_failure(
                    request,
                    request_id=request_id,
                    error_code="INTERNAL_SERVER_ERROR",
                    exception_type="AuthenticationDependencyError",
                )
                return _problem_response(_server_problem(request_id=request_id))
            request.state.auth_context = auth
            request.state.request_context = context
            request_context_token = bind_request_context(context)
            try:
                response = await call_next(request)
            except MaintenanceContractError:
                return _maintenance_problem_response(request_id=context.request_id)
            if writer_permit is not None and command_requires_permit:
                try:
                    if writer_renewer is not None:
                        writer_renewer.stop()
                        writer_renewer.raise_if_failed()
                    retention_seconds = current_writer_permit_retention_seconds()
                    if response.status_code < 400 and retention_seconds is not None:
                        await run_in_threadpool(
                            resolved_maintenance_write_gate.retain_writer_permit,
                            writer_permit.permit_id,
                            lease_seconds=retention_seconds,
                        )
                        writer_permit_retained = True
                    await run_in_threadpool(
                        resolved_maintenance_write_gate.assert_writer_permit,
                        writer_permit.permit_id,
                    )
                except MaintenanceContractError:
                    return _maintenance_problem_response(request_id=context.request_id)
            raw_retry_after = response.headers.get("Retry-After")
            response_retry_after = (
                _safe_retry_after_seconds(raw_retry_after)
                if response.status_code in {429, 503}
                else None
            )
            if raw_retry_after is not None:
                del response.headers["Retry-After"]
            if response_retry_after is not None:
                response.headers["Retry-After"] = str(response_retry_after)
            if response.status_code >= 500 and not _is_declared_feature_unavailable(
                request,
                response,
                marker=declared_feature_unavailable_marker,
            ):
                _log_security_failure(
                    request,
                    request_id=context.request_id,
                    error_code="INTERNAL_SERVER_ERROR",
                    exception_type="UnsafeHTTPResponse",
                )
                response = _problem_response(
                    _server_problem(
                        request_id=context.request_id,
                        instance=_safe_route_locator(request),
                        status=response.status_code,
                        retry_after_seconds=response_retry_after,
                    )
                )
            if auth is not None and response.status_code >= 400:
                response.headers["Cache-Control"] = "private, no-store"
            preserve_strong_etag(response.headers)
            response.headers["X-Request-ID"] = context.request_id
            return response
        finally:
            if writer_renewer is not None:
                writer_renewer.stop()
            if request_context_token is not None:
                reset_request_context(request_context_token)
            if session_mutation_token is not None:
                reset_session_mutations_allowed(session_mutation_token)
            if writer_token is not None:
                reset_writer_permit(writer_token)
            if writer_retention_token is not None:
                reset_writer_permit_retention(writer_retention_token)
            if writer_permit is not None and not writer_permit_retained:
                await run_in_threadpool(
                    resolved_maintenance_write_gate.release_writer_permit, writer_permit.permit_id
                )

    @app.middleware("http")
    async def structured_access_log_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        request_id = _request_id(request)
        request.state.request_id = request_id
        correlation_token = bind_log_correlation(LogCorrelation(request_id=request_id))
        started_at = time.perf_counter()
        status_code = 500
        error_type: str | None = None
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        except Exception as exc:
            error_type = type(exc).__name__
            raise
        finally:
            operation_id = request.path_params.get("operation_id")
            route = _safe_route_locator(request)
            duration_seconds = time.perf_counter() - started_at
            HTTP_REQUESTS.labels(
                route=route or "unmatched",
                method=request.method,
                status_class=f"{status_code // 100}xx",
                status_code=str(status_code),
            ).inc()
            HTTP_REQUEST_DURATION.labels(
                route=route or "unmatched",
                method=request.method,
            ).observe(duration_seconds)
            log_event(
                logger,
                logging.ERROR if status_code >= 500 else logging.INFO,
                "HTTP.REQUEST_COMPLETED",
                request_id=request_id,
                operation_id=operation_id if isinstance(operation_id, str) else None,
                duration_ms=round(duration_seconds * 1000, 3),
                error_type=error_type,
                route=route,
                http_method=request.method,
                status_code=status_code,
            )
            reset_log_correlation(correlation_token)

    @app.exception_handler(ProblemException)
    async def handle_problem(request: Request, exc: ProblemException) -> JSONResponse:
        context = _request_context_from_state(request)
        problem = exc.problem.model_copy(
            update={
                "request_id": context.request_id,
                "instance": _safe_route_locator(request),
            }
        )
        if problem.status >= 500 and problem.status != 501:
            _log_security_failure(
                request,
                request_id=context.request_id,
                error_code="INTERNAL_SERVER_ERROR",
                exception_type="ProblemException",
            )
        safe_problem = _safe_problem(problem)
        if safe_problem.status == 501:
            request.state._declared_feature_unavailable_marker = declared_feature_unavailable_marker
        return _problem_response(safe_problem)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        context = _request_context_from_state(request)
        detail = SAFE_VALIDATION_DETAIL
        if getattr(request.scope.get("route"), "operation_id", None) == "saveCaptureSchemeDraft":
            from hc_data_platform.capture_schemes.save_errors import save_validation_hint

            reason, detail = save_validation_hint(exc.errors())
            log_event(logger, logging.INFO, "CAPTURE.DRAFT_VALIDATION_FAILED", request_id=context.request_id,
                      error_type=reason, route=_safe_route_locator(request), http_method=request.method,
                      status_code=422)
        return _problem_response(
            ProblemDetails(
                type="https://hc-data-platform.invalid/problems/request-validation",
                title=SAFE_VALIDATION_TITLE,
                status=422,
                detail=detail,
                instance=_safe_route_locator(request),
                code="REQUEST_VALIDATION_FAILED",
                request_id=context.request_id,
                retryable=False,
                details={"errors": _safe_validation_errors(exc)},
            )
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        context = _request_context_from_state(request)
        status = exc.status_code if 400 <= exc.status_code <= 599 else 500
        retry_after_header = next(
            (value for name, value in (exc.headers or {}).items() if name.lower() == "retry-after"),
            None,
        )
        retry_after_seconds = (
            _safe_retry_after_seconds(retry_after_header) if status in {429, 503} else None
        )
        if status >= 500:
            _log_security_failure(
                request,
                request_id=context.request_id,
                error_code="INTERNAL_SERVER_ERROR",
                exception_type="HTTPException",
            )
        title = safe_http_status_title(status)
        detail = safe_http_status_detail(status)
        response = _problem_response(
            ProblemDetails(
                type=f"https://hc-data-platform.invalid/problems/http-{status}",
                title=title,
                status=status,
                detail=detail,
                instance=_safe_route_locator(request),
                code=f"HTTP_{status}",
                request_id=context.request_id,
                retryable=retry_after_seconds is not None,
                retry_after_seconds=retry_after_seconds,
            )
        )
        if exc.headers is not None and status < 500:
            for name, value in exc.headers.items():
                normalized_name = name.lower()
                safe_allow = normalized_name == "allow" and bool(
                    re.fullmatch(r"[A-Z]+(?:,\s*[A-Z]+)*", value)
                )
                if normalized_name in _SAFE_HTTP_HEADERS and safe_allow:
                    response.headers[name] = value
        return response

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        context = _request_context_from_state(request)
        del exc
        _log_security_failure(
            request,
            request_id=context.request_id,
            error_code="INTERNAL_SERVER_ERROR",
            exception_type="UnhandledException",
        )
        return _problem_response(
            _server_problem(
                request_id=context.request_id,
                instance=_safe_route_locator(request),
            )
        )

    @app.get("/health/live", tags=["health"])
    async def live() -> dict[str, str]:
        return {"status": "live"}

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(content=_safe_metrics_payload(), media_type=CONTENT_TYPE_LATEST)

    readiness_cache_ttl_seconds = 0.0 if resolved_settings.environment == "test" else 5.0
    readiness_lock = asyncio.Lock()
    cached_ready_at: float | None = None

    @app.get(
        "/health/ready",
        tags=["health"],
        response_model=PublicReadinessReport,
        responses={503: {"model": ProblemDetails, "description": "A dependency is not ready"}},
    )
    async def ready(request: Request) -> PublicReadinessReport | JSONResponse:
        nonlocal cached_ready_at
        if (
            readiness_cache_ttl_seconds > 0
            and cached_ready_at is not None
            and (time.monotonic() - cached_ready_at) < readiness_cache_ttl_seconds
        ):
            return PublicReadinessReport()
        async with readiness_lock:
            if (
                readiness_cache_ttl_seconds > 0
                and cached_ready_at is not None
                and (time.monotonic() - cached_ready_at) < readiness_cache_ttl_seconds
            ):
                return PublicReadinessReport()
            report = await check_readiness(
                probes,
                timeout_seconds=resolved_settings.readiness_timeout_seconds,
            )
            if report.status == "ready" and readiness_cache_ttl_seconds > 0:
                cached_ready_at = time.monotonic()
        if report.status != "ready":
            context = _request_context_from_state(request)
            return _problem_response(
                ProblemDetails(
                    type="https://hc-data-platform.invalid/problems/service-not-ready",
                    title=SAFE_NOT_READY_TITLE,
                    status=503,
                    detail=SAFE_NOT_READY_DETAIL,
                    instance=_safe_route_locator(request),
                    code="SERVICE_NOT_READY",
                    request_id=context.request_id,
                    retryable=True,
                )
            )
        return PublicReadinessReport()


