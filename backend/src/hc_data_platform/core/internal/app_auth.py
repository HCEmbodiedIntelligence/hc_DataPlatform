"""Request authentication and RequestContext resolution helpers."""

from __future__ import annotations

from fastapi import Request

from hc_data_platform.security.access_service import AccessService
from hc_data_platform.security.auth import AuthContext, JwtVerifier
from hc_data_platform.security.scope import ScopeGuard

from ..config import Settings
from ..context import RequestContext
from ..errors import ProblemDetails, ProblemException, problem
from .app_problems import (
    _PUBLIC_API_OPERATIONS,
    _ROBOT_INGEST_UPLOAD_PREFIX,
    _request_id,
)

_SESSION_LOGOUT_OPERATION = ("/api/v1/auth/session:logout", "POST")


def _request_context_from_state(request: Request) -> RequestContext:
    context = getattr(request.state, "request_context", None)
    if isinstance(context, RequestContext):
        return context
    request_id = getattr(request.state, "request_id", None)
    return RequestContext(
        request_id=request_id if isinstance(request_id, str) else _request_id(request)
    )



def _jwt_verifier_from_settings(settings: Settings) -> JwtVerifier | None:
    if settings.jwt_jwks_url is not None:
        return JwtVerifier(
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            algorithms=settings.jwt_algorithms,
            jwks_url=settings.jwt_jwks_url,
        )
    if settings.jwt_signing_key is not None:
        return JwtVerifier(
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            algorithms=settings.jwt_algorithms,
            key=settings.jwt_signing_key.get_secret_value(),
        )
    return None


def _authenticate_request(
    request: Request,
    verifier: JwtVerifier | None,
    access_service: AccessService,
) -> AuthContext | None:
    if (request.url.path, request.method.lower()) in _PUBLIC_API_OPERATIONS:
        return None
    # Robot tokens are non-JWT device credentials. Their route dependency performs
    # indexed HMAC verification and constructs RobotIngestAuthContext; user JWTs can
    # never manufacture that principal type.
    if request.url.path.startswith(_ROBOT_INGEST_UPLOAD_PREFIX):
        return None
    authorization = request.headers.get("Authorization")
    if authorization is None:
        return None
    scheme, separator, credentials = authorization.partition(" ")
    if scheme.lower() != "bearer" or not separator or not credentials.strip():
        raise ProblemException(
            ProblemDetails(
                type="https://hc-data-platform.invalid/problems/invalid-authorization-header",
                title="Invalid authorization header",
                status=401,
                detail="Authorization must contain one Bearer access token.",
                code="INVALID_AUTHORIZATION_HEADER",
                retryable=False,
            )
        )
    token = credentials.strip()
    if token.startswith(AccessService.TOKEN_PREFIX):
        auth = access_service.authenticate_access_token(
            token,
            request_id=str(request.state.request_id),
        )
        if auth is None:
            if (request.url.path, request.method.upper()) == _SESSION_LOGOUT_OPERATION:
                # A retry after a successful logout must remain a non-enumerating 204.  Only
                # this exact operation may receive a revoked opaque credential without an
                # authenticated request context; its route still requires Bearer syntax.
                return None
            raise ProblemException(
                ProblemDetails(
                    type="https://hc-data-platform.invalid/problems/session-invalid",
                    title="Session invalid",
                    status=401,
                    detail="The session is revoked or no longer valid.",
                    code="SESSION_INVALID",
                    retryable=False,
                )
            )
        return auth
    if verifier is None:
        raise ProblemException(
            ProblemDetails(
                type="https://hc-data-platform.invalid/problems/authentication-unavailable",
                title="Authentication unavailable",
                status=503,
                detail="The API has no JWT verification key source configured.",
                code="AUTHENTICATION_UNAVAILABLE",
                retryable=False,
            )
        )
    return verifier.verify(token)


def _request_context(
    request: Request,
    *,
    request_id: str,
    auth: AuthContext | None,
) -> RequestContext:
    organization_id = request.headers.get("X-Organization-Id")
    project_id = request.headers.get("X-Project-ID")
    region_code = request.headers.get("X-Region-Code")
    if auth is None:
        organization_id = None
        project_id = None
        region_code = None
    elif project_id is not None:
        ScopeGuard.require(auth, project_id, region_code, organization_id)
    elif organization_id and not auth.is_platform_admin and organization_id not in auth.organization_ids:
        raise problem(status=403,code="ORGANIZATION_SCOPE_DENIED",title="Organization access denied",detail="组织不在当前账号的授权范围内。")
    return RequestContext(
        request_id=request_id,
        organization_id=organization_id,
        project_id=project_id,
        subject_id=None if auth is None else auth.subject_id,
        region_code=region_code,
        service_identity=False if auth is None else auth.service_identity,
        platform_admin=False if auth is None else auth.is_platform_admin,
    )

