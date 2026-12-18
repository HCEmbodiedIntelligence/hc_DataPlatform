"""Problem-details sanitization, metrics filtering, and error response helpers."""

from __future__ import annotations

import logging
import re
from http import HTTPStatus
from typing import Literal
from uuid import UUID, uuid4

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from prometheus_client import generate_latest
from pydantic import BaseModel, ConfigDict
from starlette.responses import Response

from hc_data_platform.core.error_messages import (
    SAFE_5XX_PRODUCT_CODES,
    SAFE_MAINTENANCE_DETAIL,
    SAFE_MAINTENANCE_TITLE,
    SAFE_NOT_READY_TITLE,
    SAFE_SERVER_ERROR_DETAIL,
    SAFE_SERVER_ERROR_TITLE,
    localize_problem,
    safe_http_status_title,
)
from hc_data_platform.security.access_service import AccessService

from ..errors import ProblemDetails
from ..structured_logging import log_event

logger = logging.getLogger("hc_data_platform.core.app")

_SAFE_REQUEST_ID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
_SAFE_ERROR_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_SAFE_VALIDATION_TYPE = re.compile(r"^[a-z][a-z0-9_.]{0,127}$")
_SENSITIVE_TEXT = re.compile(
    r"(?i)(?:authorization|cookie|password|secret|access[_-]?key|session[_-]?token|"
    r"postgres(?:ql)?(?:\+asyncpg)?://|s3://|oss://|minio://|"
    r"(?:x-amz-(?:signature|credential)|ossaccesskeyid)|"
    r"traceback \(most recent call last\)|object[_-]?(?:key|path)|signed[_-]?url|dsn)"
)
_SENSITIVE_DETAIL_KEYS = re.compile(
    r"(?i)(?:authorization|cookie|password|secret|token|credential|dsn|url|uri|"
    r"object|manifest|bucket|path|stack|traceback|request_body)"
)
_UNTRUSTED_DETAIL_TEXT_KEYS = re.compile(
    r"(?i)^(?:detail|error|exception|message|msg|reason|stack|traceback)$"
)
_FORBIDDEN_METRIC_LABEL = re.compile(
    r"(?:^|[{,])\s*(?:principal|subject|user|project|tenant|region|resource|workflow|"
    r"dataset|profile|object|manifest|bucket|session|token|secret|key|dsn|url|uri)"
    r"(?:_[a-z0-9]+)*\s*="
)
_SAFE_HTTP_HEADERS = frozenset({"allow"})
_PUBLIC_API_OPERATIONS = frozenset(
    {
        (
            "/api/v1/organizations/{organization_id}/robot-model-assets/content",
            "get",
        ),
        (
            "/api/v1/organizations/{organization_id}/robot-model-assets/upload-part",
            "put",
        ),
        ("/api/v1/auth/registrations", "post"),
        ("/api/v1/auth/sessions", "post"),
        ("/api/v1/auth/config", "get"),
        ("/api/v1/auth/password-recovery-requests", "post"),
        ("/api/v1/auth/password-recovery-confirmations", "post"),
        ("/api/v1/capabilities/auto-annotation", "get"),
        ("/api/v1/platform/version", "get"),
    }
)
_ROBOT_INGEST_UPLOAD_PREFIX = (
    "/api/v1/robot-ingest/uploads",
    "/api/v1/robot-ingest/heartbeat",
    "/api/v1/robot-ingest/connections:redeem",
    "/api/v1/robot-ingest/teleoperation/",
    "/api/v1/robot-ingest/me",
    "/api/v1/robot-ingest/tasks",
)
_SAFE_EXCEPTION_TYPES = frozenset(
    {
        "AuthenticationDependencyError",
        "HTTPException",
        "ProblemException",
        "UnhandledException",
        "UnsafeHTTPResponse",
    }
)
_VALIDATION_SOURCES = frozenset({"body", "cookie", "header", "path", "query"})
_SAFE_DETAIL_TEXT_VALUES = frozenset({"Invalid value"})

_REDACTION_MARKER = "[REDACTED]"

_MAINTENANCE_CONTROL_PREFIX = "/api/v1/platform/maintenance-operations"
_COMMAND_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class PublicReadinessReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["ready"] = "ready"


def _request_id(request: Request) -> str:
    state_request_id = getattr(request.state, "request_id", None)
    supplied = (
        (
            state_request_id
            if isinstance(state_request_id, str)
            else request.headers.get("X-Request-ID", "")
        )
        .strip()
        .lower()
    )
    if _SAFE_REQUEST_ID.fullmatch(supplied):
        try:
            return str(UUID(supplied))
        except ValueError:
            pass
    return str(uuid4())


def _safe_business_text(value: object, *, fallback: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 1024:
        return fallback
    if any(ord(character) < 32 and character not in "\t" for character in value):
        return fallback
    if _SENSITIVE_TEXT.search(value):
        return fallback
    return value


def _safe_details_value(value: object, *, depth: int = 0) -> object:
    if depth >= 5:
        return _REDACTION_MARKER
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _safe_business_text(value, fallback=_REDACTION_MARKER)
    if isinstance(value, (list, tuple)):
        return [_safe_details_value(item, depth=depth + 1) for item in value[:50]]
    if isinstance(value, dict):
        sanitized: dict[str, object] = {}
        for raw_key, item in list(value.items())[:50]:
            key = str(raw_key)[:128]
            if _SENSITIVE_DETAIL_KEYS.search(key):
                sanitized[key] = _REDACTION_MARKER
            elif _UNTRUSTED_DETAIL_TEXT_KEYS.fullmatch(key):
                sanitized[key] = (
                    item
                    if isinstance(item, str) and item in _SAFE_DETAIL_TEXT_VALUES
                    else _REDACTION_MARKER
                )
            else:
                sanitized[key] = _safe_details_value(item, depth=depth + 1)
        return sanitized
    return _REDACTION_MARKER


def _safe_route_locator(request: Request) -> str | None:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if not isinstance(path, str) or not path.startswith("/") or len(path) > 256:
        return None
    return path


def _server_problem(
    *,
    request_id: str,
    instance: str | None = None,
    status: int = 500,
    retry_after_seconds: int | None = None,
) -> ProblemDetails:
    try:
        normalized_status = status if status >= 500 else 500
        HTTPStatus(normalized_status)
    except ValueError:
        normalized_status = 500
    code = "INTERNAL_SERVER_ERROR" if normalized_status == 500 else f"HTTP_{normalized_status}"
    title = SAFE_NOT_READY_TITLE if normalized_status == 503 else SAFE_SERVER_ERROR_TITLE
    return ProblemDetails(
        type=f"https://hc-data-platform.invalid/problems/http-{normalized_status}",
        title=title,
        status=normalized_status,
        detail=SAFE_SERVER_ERROR_DETAIL,
        instance=instance,
        code=code,
        request_id=request_id,
        retryable=True,
        retry_after_seconds=(retry_after_seconds if normalized_status == 503 else None),
    )


def _safe_problem(problem: ProblemDetails) -> ProblemDetails:
    # 501 is an intentionally declared product boundary, not an unexpected
    # server failure. Keep its sanitized contract code so clients can present
    # the approved "feature unavailable" state without guessing from HTTP.
    if problem.status == 503 and problem.code == "PLATFORM_MAINTENANCE":
        return problem.model_copy(
            update={
                "type": "https://hc-data-platform.invalid/problems/platform-maintenance",
                "title": SAFE_MAINTENANCE_TITLE,
                "detail": SAFE_MAINTENANCE_DETAIL,
                "retryable": True,
                "retry_after_seconds": 10,
                "details": {},
            }
        )
    if problem.status in {502, 503} and problem.code in SAFE_5XX_PRODUCT_CODES:
        safe_title, safe_detail = SAFE_5XX_PRODUCT_CODES[problem.code]
        return problem.model_copy(
            update={
                "title": safe_title,
                "detail": safe_detail,
                "details": {},
            }
        )
    if problem.status >= 500 and problem.status != 501:
        return _server_problem(
            request_id=problem.request_id or str(uuid4()),
            instance=problem.instance,
            status=problem.status,
            retry_after_seconds=problem.retry_after_seconds,
        )
    sanitized = problem.model_copy(
        update={
            "title": _safe_business_text(
                problem.title, fallback=safe_http_status_title(problem.status)
            ),
            "detail": _safe_business_text(
                problem.detail,
                fallback="请求未成功完成，请核对操作内容后重试。",
            ),
            "code": (
                problem.code if _SAFE_ERROR_CODE.fullmatch(problem.code) else "REQUEST_FAILED"
            ),
            "details": _safe_details_value(problem.details),
        }
    )
    return localize_problem(sanitized)


def _log_security_failure(
    request: Request,
    *,
    request_id: str,
    error_code: str,
    exception_type: str,
) -> None:
    # Every value is either server-generated or selected from a closed set.  In particular,
    # do not add exception messages, raw request paths, headers, bodies, or object locators.
    safe_error_code = (
        error_code if _SAFE_ERROR_CODE.fullmatch(error_code) else "INTERNAL_SERVER_ERROR"
    )
    log_event(
        logger,
        logging.ERROR,
        f"HTTP.REQUEST_FAILED.{safe_error_code}",
        request_id=request_id,
        error_type=(
            exception_type if exception_type in _SAFE_EXCEPTION_TYPES else "UnhandledException"
        ),
        route=_safe_route_locator(request),
        http_method=request.method,
    )


def _safe_metrics_payload() -> bytes:
    safe_lines: list[str] = []
    for line in generate_latest().decode("utf-8", errors="replace").splitlines(keepends=True):
        if not line.startswith("#") and (
            _FORBIDDEN_METRIC_LABEL.search(line) or _SENSITIVE_TEXT.search(line)
        ):
            continue
        safe_lines.append(line)
    return "".join(safe_lines).encode("utf-8")


def _problem_response(problem: ProblemDetails) -> JSONResponse:
    problem = _safe_problem(problem)
    response = JSONResponse(
        status_code=problem.status,
        content=problem.model_dump(mode="json", exclude_none=True),
        media_type="application/problem+json",
    )
    if problem.request_id is not None:
        response.headers["X-Request-ID"] = problem.request_id
    if problem.retry_after_seconds is not None:
        response.headers["Retry-After"] = str(problem.retry_after_seconds)
    # Problems can contain scope-bound state (for example, whether a product
    # capability is currently approved), so never permit an intermediary to
    # reuse one across sessions.
    response.headers["Cache-Control"] = "no-store"
    return response


def _maintenance_problem_response(*, request_id: str) -> JSONResponse:
    return _problem_response(
        ProblemDetails(
            type="https://hc-data-platform.invalid/problems/platform-maintenance",
            title=SAFE_MAINTENANCE_TITLE,
            status=503,
            detail=SAFE_MAINTENANCE_DETAIL,
            code="PLATFORM_MAINTENANCE",
            request_id=request_id,
            retryable=True,
            retry_after_seconds=10,
        )
    )


def _requires_writer_permit(request: Request) -> bool:
    return request.method in _COMMAND_METHODS and not _is_maintenance_control(request)


def _is_maintenance_control(request: Request) -> bool:
    return request.url.path.startswith(_MAINTENANCE_CONTROL_PREFIX)


def _uses_opaque_access_token(request: Request) -> bool:
    if (request.url.path, request.method.lower()) in _PUBLIC_API_OPERATIONS or (
        request.url.path.startswith(_ROBOT_INGEST_UPLOAD_PREFIX)
    ):
        return False
    authorization = request.headers.get("Authorization")
    if authorization is None:
        return False
    scheme, separator, credentials = authorization.partition(" ")
    return bool(
        scheme.lower() == "bearer"
        and separator
        and credentials.strip().startswith(AccessService.TOKEN_PREFIX)
    )


def _safe_retry_after_seconds(value: object) -> int | None:
    """Accept bounded RFC 9110 delay-seconds, never dates or signed/decimal values."""

    if not isinstance(value, str) or re.fullmatch(r"[0-9]{1,5}", value) is None:
        return None
    seconds = int(value)
    return seconds if 1 <= seconds <= 86_400 else None


def _is_declared_feature_unavailable(
    request: Request,
    response: Response,
    *,
    marker: object,
) -> bool:
    """Trust only a 501 sanitized by the registered ProblemException handler."""

    content_type = response.headers.get("content-type", "").partition(";")[0].lower()
    return (
        getattr(request.state, "_declared_feature_unavailable_marker", None) is marker
        and response.status_code == 501
        and content_type == "application/problem+json"
    )


def _http_status_title(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "HTTP request failed"


def _safe_validation_errors(exc: RequestValidationError) -> list[dict[str, object]]:
    """Return useful locations and messages without echoing request inputs or validator context."""

    errors: list[dict[str, object]] = []
    for error in exc.errors()[:50]:
        raw_type = str(error.get("type", "validation_error"))
        error_type = raw_type if _SAFE_VALIDATION_TYPE.fullmatch(raw_type) else "validation_error"
        raw_location = error.get("loc", ())
        source = (
            str(raw_location[0])
            if isinstance(raw_location, (list, tuple)) and raw_location
            else "request"
        )
        errors.append(
            {
                "type": error_type,
                "loc": [source] if source in _VALIDATION_SOURCES else ["request"],
                "msg": "Invalid value",
            }
        )
    return errors

