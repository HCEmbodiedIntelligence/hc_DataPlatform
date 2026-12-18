"""Shared router dependencies, response schemas, and helpers for security HTTP routes."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, Header, Request, Response

from hc_data_platform.core.config import Settings
from hc_data_platform.core.errors import problem

from ..abuse import client_network_from_request
from ..access_repository import InMemoryAccessRepository
from ..access_service import AccessService
from ..admin_accounts import (
    AdminAccountService,
)
from ..recovery import (
    AccountRecoveryService,
)

_default_service = AccessService(InMemoryAccessRepository())

def _problem_detail_response(description: str) -> dict[str, Any]:
    return {
        "description": description,
        "content": {
            "application/problem+json": {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}
        },
    }


PROBLEM_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: _problem_detail_response("Authentication failed or is required."),
    403: _problem_detail_response("The exact project scope is not granted."),
    409: _problem_detail_response("State, concurrency, or idempotency conflict."),
    422: _problem_detail_response("The request violates the API contract."),
    429: {
        "description": "An authentication security or session-admission policy denied the request.",
        "headers": {
            "Retry-After": {
                "description": "Bounded decimal delay-seconds before a retry.",
                "schema": {"type": "integer", "minimum": 1, "maximum": 86_400},
            }
        },
        "content": {
            "application/problem+json": {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}
        },
    },
}

ACCOUNT_ADMIN_PROBLEM_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: PROBLEM_RESPONSES[401],
    403: PROBLEM_RESPONSES[403],
    409: PROBLEM_RESPONSES[409],
    412: _problem_detail_response("The account changed after the administrator read it."),
    422: PROBLEM_RESPONSES[422],
}

ACCOUNT_ADMIN_CREATE_PROBLEM_RESPONSES: dict[int | str, dict[str, Any]] = {
    key: ACCOUNT_ADMIN_PROBLEM_RESPONSES[key] for key in (401, 403, 409, 422)
}
MANAGED_ACCOUNT_MUTATION_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Current managed-account representation.",
        "headers": {
            "Cache-Control": {
                "description": "Authentication material must not be cached.",
                "schema": {"type": "string", "const": "private, no-store"},
            }
        },
    },
    **ACCOUNT_ADMIN_PROBLEM_RESPONSES,
}
MANAGED_ACCOUNT_DELETE_RESPONSES: dict[int | str, dict[str, Any]] = {
    204: {
        "description": "Account soft-deleted and active sessions revoked.",
        "headers": {
            "Cache-Control": {
                "description": "Authentication material must not be cached.",
                "schema": {"type": "string", "const": "private, no-store"},
            }
        },
    },
    **ACCOUNT_ADMIN_PROBLEM_RESPONSES,
}

CLIENT_NETWORK_INVALID_RESPONSE: dict[str, Any] = _problem_detail_response("The client-network attribution is malformed or untrusted.")
AUTH_CHALLENGE_DENIED_RESPONSE: dict[str, Any] = _problem_detail_response("A required public-authentication challenge is absent or was rejected.")
AUTH_CHALLENGE_UNAVAILABLE_RESPONSE: dict[str, Any] = _problem_detail_response("A required authentication security provider is temporarily unavailable.")

NO_STORE_RESPONSE_HEADER: dict[str, Any] = {
    "description": "Authentication and authorization material must not be cached.",
    "schema": {"type": "string", "const": "private, no-store"},
}
ACCOUNT_ETAG_RESPONSE_HEADER: dict[str, Any] = {
    "description": "Strong account mutation version.",
    "schema": {"type": "string", "pattern": r'^"v[1-9][0-9]*"$'},
}
NO_STORE_RESPONSE_HEADERS = {"Cache-Control": NO_STORE_RESPONSE_HEADER}
READ_SCOPE_PROBLEM_RESPONSES: dict[int | str, dict[str, Any]] = {
    key: PROBLEM_RESPONSES[key] for key in (401, 403, 422)
}
ACCOUNT_RESPONSE_HEADERS = {
    "Cache-Control": NO_STORE_RESPONSE_HEADER,
    "ETag": ACCOUNT_ETAG_RESPONSE_HEADER,
}


def configure_access_service(service: AccessService) -> None:
    global _default_service
    _default_service = service


def get_access_service(request: Request) -> AccessService:
    configured = getattr(request.app.state, "access_service", None)
    return configured if isinstance(configured, AccessService) else _default_service


AccessServiceDependency = Annotated[AccessService, Depends(get_access_service)]


def get_account_recovery_service(request: Request) -> AccountRecoveryService:
    configured = getattr(request.app.state, "account_recovery_service", None)
    if not isinstance(configured, AccountRecoveryService):
        raise RuntimeError("account recovery service is not configured")
    return configured


AccountRecoveryServiceDependency = Annotated[
    AccountRecoveryService,
    Depends(get_account_recovery_service),
]


def get_admin_account_service(request: Request) -> AdminAccountService:
    configured = getattr(request.app.state, "admin_account_service", None)
    if not isinstance(configured, AdminAccountService):
        raise RuntimeError("admin account service is not configured")
    return configured


AdminAccountServiceDependency = Annotated[
    AdminAccountService,
    Depends(get_admin_account_service),
]
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=256)]
IfMatch = Annotated[str, Header(alias="If-Match", min_length=3, max_length=128)]
ChallengeResponse = Annotated[
    str | None,
    Header(alias="X-Auth-Challenge-Response", min_length=1, max_length=2_048),
]


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


def _bearer_token(request: Request) -> str:
    authorization = request.headers.get("Authorization", "")
    scheme, separator, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not separator or not token.strip():
        raise problem(
            status=401,
            code="AUTHENTICATION_REQUIRED",
            title="Authentication required",
            detail="A current Bearer session is required.",
        )
    return token.strip()


def _public_client_network(request: Request) -> str | None:
    """Resolve the network only when the distributed policy is enabled."""

    settings = getattr(request.app.state, "settings", None)
    if not isinstance(settings, Settings):
        raise RuntimeError("application settings are not configured")
    if not settings.auth_abuse_enabled:
        return None
    return client_network_from_request(
        peer_host=None if request.client is None else request.client.host,
        forwarded_for=request.headers.get("X-Forwarded-For"),
        mode=settings.auth_client_ip_mode,
        trusted_proxy_cidrs=settings.auth_trusted_proxy_cidrs,
    )
