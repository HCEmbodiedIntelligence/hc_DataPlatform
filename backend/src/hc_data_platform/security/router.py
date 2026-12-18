"""HTTP boundary for direct accounts and project-scoped access requests."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response, status

from hc_data_platform.core.context import current_request_context

from .access_models import (
    AccountAccessOverview,
    AccountAccessRequest,
    AccountNotificationPage,
    AccountNotificationState,
    AccountNotificationUnreadCount,
    AccountProfileUpdate,
    AccountSettings,
    LoginCommand,
    OrganizationMembershipRequestCreate,
    OwnSessionList,
    PasswordChangeCommand,
    PasswordChangeResult,
    PublicAuthConfiguration,
    RegistrationCommand,
    RegistrationResult,
    SessionBootstrap,
    SessionCreated,
)
from .http import PresentedBearerToken, VerifiedAuth
from .internal.router_admin import router as _admin_router
from .internal.router_governance import router as _governance_router
from .internal.router_requests import router as _requests_router
from .internal.router_support import (
    ACCOUNT_ADMIN_CREATE_PROBLEM_RESPONSES as ACCOUNT_ADMIN_CREATE_PROBLEM_RESPONSES,
)
from .internal.router_support import (
    ACCOUNT_ADMIN_PROBLEM_RESPONSES as ACCOUNT_ADMIN_PROBLEM_RESPONSES,
)
from .internal.router_support import (
    ACCOUNT_ETAG_RESPONSE_HEADER as ACCOUNT_ETAG_RESPONSE_HEADER,
)
from .internal.router_support import (
    ACCOUNT_RESPONSE_HEADERS as ACCOUNT_RESPONSE_HEADERS,
)
from .internal.router_support import (
    AUTH_CHALLENGE_DENIED_RESPONSE as AUTH_CHALLENGE_DENIED_RESPONSE,
)
from .internal.router_support import (
    AUTH_CHALLENGE_UNAVAILABLE_RESPONSE as AUTH_CHALLENGE_UNAVAILABLE_RESPONSE,
)
from .internal.router_support import (
    CLIENT_NETWORK_INVALID_RESPONSE as CLIENT_NETWORK_INVALID_RESPONSE,
)
from .internal.router_support import (
    MANAGED_ACCOUNT_DELETE_RESPONSES as MANAGED_ACCOUNT_DELETE_RESPONSES,
)
from .internal.router_support import (
    MANAGED_ACCOUNT_MUTATION_RESPONSES as MANAGED_ACCOUNT_MUTATION_RESPONSES,
)
from .internal.router_support import (
    NO_STORE_RESPONSE_HEADER as NO_STORE_RESPONSE_HEADER,
)
from .internal.router_support import (
    NO_STORE_RESPONSE_HEADERS as NO_STORE_RESPONSE_HEADERS,
)
from .internal.router_support import (
    PROBLEM_RESPONSES as PROBLEM_RESPONSES,
)
from .internal.router_support import (
    READ_SCOPE_PROBLEM_RESPONSES as READ_SCOPE_PROBLEM_RESPONSES,
)
from .internal.router_support import (
    AccessServiceDependency as AccessServiceDependency,
)
from .internal.router_support import (
    AccountRecoveryServiceDependency as AccountRecoveryServiceDependency,
)
from .internal.router_support import (
    AdminAccountServiceDependency as AdminAccountServiceDependency,
)
from .internal.router_support import (
    ChallengeResponse as ChallengeResponse,
)
from .internal.router_support import (
    IdempotencyKey as IdempotencyKey,
)
from .internal.router_support import (
    IfMatch as IfMatch,
)
from .internal.router_support import (
    _bearer_token as _bearer_token,
)
from .internal.router_support import (
    _no_store as _no_store,
)
from .internal.router_support import (
    _problem_detail_response as _problem_detail_response,
)
from .internal.router_support import (
    _public_client_network as _public_client_network,
)
from .internal.router_support import (
    configure_access_service as configure_access_service,
)
from .internal.router_support import (
    get_access_service as get_access_service,
)
from .internal.router_support import (
    get_account_recovery_service as get_account_recovery_service,
)
from .internal.router_support import (
    get_admin_account_service as get_admin_account_service,
)
from .recovery import (
    PasswordRecoveryAccepted,
    PasswordRecoveryCompleted,
    PasswordRecoveryConfirmation,
    PasswordRecoveryRequest,
    RecoveryEmailConfigured,
    RecoveryEmailConfirmation,
    RecoveryEmailVerificationRequest,
)

router = APIRouter(prefix="/api/v1", tags=["access"])


@router.get(
    "/auth/config",
    operation_id="getPublicAuthConfiguration",
    response_model=PublicAuthConfiguration,
    responses={
        200: {
            "description": "Current centrally configured public authentication policy.",
            "headers": NO_STORE_RESPONSE_HEADERS,
        }
    },
)
def get_public_auth_configuration(
    response: Response,
    service: AccessServiceDependency,
) -> PublicAuthConfiguration:
    _no_store(response)
    return service.public_auth_configuration()


@router.post(
    "/auth/password-recovery-requests",
    operation_id="requestPasswordRecovery",
    response_model=PasswordRecoveryAccepted,
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        202: {
            "description": "Request accepted without disclosing whether the identity exists.",
            "headers": NO_STORE_RESPONSE_HEADERS,
        },
        400: CLIENT_NETWORK_INVALID_RESPONSE,
        403: AUTH_CHALLENGE_DENIED_RESPONSE,
        422: PROBLEM_RESPONSES[422],
        429: PROBLEM_RESPONSES[429],
        503: AUTH_CHALLENGE_UNAVAILABLE_RESPONSE,
    },
)
def request_password_recovery(
    command: PasswordRecoveryRequest,
    request: Request,
    response: Response,
    service: AccountRecoveryServiceDependency,
    challenge_response: ChallengeResponse = None,
) -> PasswordRecoveryAccepted:
    _no_store(response)
    return service.request_password_recovery(
        command,
        source_network=_public_client_network(request),
        challenge_response=challenge_response,
        request_id=current_request_context().request_id,
    )


@router.post(
    "/auth/password-recovery-confirmations",
    operation_id="confirmPasswordRecovery",
    response_model=PasswordRecoveryCompleted,
    responses={
        200: {
            "description": "Password replaced and every existing session revoked.",
            "headers": NO_STORE_RESPONSE_HEADERS,
        },
        422: PROBLEM_RESPONSES[422],
    },
)
def confirm_password_recovery(
    command: PasswordRecoveryConfirmation,
    response: Response,
    service: AccountRecoveryServiceDependency,
) -> PasswordRecoveryCompleted:
    _no_store(response)
    return service.confirm_password_recovery(
        command,
        request_id=current_request_context().request_id,
    )


@router.post(
    "/account/recovery-email-verifications",
    operation_id="requestRecoveryEmailVerification",
    response_model=PasswordRecoveryAccepted,
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        202: {
            "description": "Verification message accepted for the authenticated account.",
            "headers": NO_STORE_RESPONSE_HEADERS,
        },
        401: PROBLEM_RESPONSES[401],
        409: PROBLEM_RESPONSES[409],
        422: PROBLEM_RESPONSES[422],
        503: AUTH_CHALLENGE_UNAVAILABLE_RESPONSE,
    },
)
def request_recovery_email_verification(
    command: RecoveryEmailVerificationRequest,
    response: Response,
    auth: VerifiedAuth,
    service: AccountRecoveryServiceDependency,
) -> PasswordRecoveryAccepted:
    _no_store(response)
    return service.request_recovery_email_verification(
        command,
        auth=auth,
        request_id=current_request_context().request_id,
    )


@router.post(
    "/account/recovery-email:confirm",
    operation_id="confirmRecoveryEmail",
    response_model=RecoveryEmailConfigured,
    responses={
        200: {
            "description": "Verified recovery email configured.",
            "headers": NO_STORE_RESPONSE_HEADERS,
        },
        401: PROBLEM_RESPONSES[401],
        409: PROBLEM_RESPONSES[409],
        422: PROBLEM_RESPONSES[422],
    },
)
def confirm_recovery_email(
    command: RecoveryEmailConfirmation,
    response: Response,
    auth: VerifiedAuth,
    service: AccountRecoveryServiceDependency,
) -> RecoveryEmailConfigured:
    _no_store(response)
    return service.confirm_recovery_email(
        command,
        auth=auth,
        request_id=current_request_context().request_id,
    )


@router.post(
    "/auth/registrations",
    operation_id="registerAccount",
    response_model=RegistrationResult,
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {
            "description": "Account created. The first registered account is the platform admin.",
            "headers": NO_STORE_RESPONSE_HEADERS,
        },
        400: CLIENT_NETWORK_INVALID_RESPONSE,
        403: AUTH_CHALLENGE_DENIED_RESPONSE,
        409: PROBLEM_RESPONSES[409],
        422: PROBLEM_RESPONSES[422],
        429: PROBLEM_RESPONSES[429],
        503: AUTH_CHALLENGE_UNAVAILABLE_RESPONSE,
    },
)
def register_account(
    command: RegistrationCommand,
    request: Request,
    response: Response,
    service: AccessServiceDependency,
    challenge_response: ChallengeResponse = None,
) -> RegistrationResult:
    _no_store(response)
    return service.register(
        command,
        request_id=current_request_context().request_id,
        source_network=_public_client_network(request),
        challenge_response=challenge_response,
    )


@router.post(
    "/auth/sessions",
    operation_id="createSession",
    response_model=SessionCreated,
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {
            "description": "Opaque Bearer session created.",
            "headers": NO_STORE_RESPONSE_HEADERS,
        },
        400: CLIENT_NETWORK_INVALID_RESPONSE,
        403: AUTH_CHALLENGE_DENIED_RESPONSE,
        401: PROBLEM_RESPONSES[401],
        422: PROBLEM_RESPONSES[422],
        429: PROBLEM_RESPONSES[429],
        503: AUTH_CHALLENGE_UNAVAILABLE_RESPONSE,
    },
)
def create_session(
    command: LoginCommand,
    request: Request,
    response: Response,
    service: AccessServiceDependency,
    challenge_response: ChallengeResponse = None,
) -> SessionCreated:
    _no_store(response)
    return service.login(
        command,
        request_id=current_request_context().request_id,
        source_network=_public_client_network(request),
        challenge_response=challenge_response,
    )


@router.get(
    "/auth/session/bootstrap",
    operation_id="getSessionBootstrap",
    response_model=SessionBootstrap,
    responses={
        200: {
            "description": "Current principal and effective access.",
            "headers": NO_STORE_RESPONSE_HEADERS,
        },
        401: PROBLEM_RESPONSES[401],
        422: PROBLEM_RESPONSES[422],
    },
)
def bootstrap_session(
    request: Request,
    response: Response,
    _: VerifiedAuth,
    service: AccessServiceDependency,
    include_organization_capabilities: bool = False,
) -> SessionBootstrap | Response:
    _no_store(response)
    bootstrap = service.bootstrap(
        _bearer_token(request),
        request_id=current_request_context().request_id,
    )

    if include_organization_capabilities:
        return bootstrap
    return Response(
        content=bootstrap.model_dump_json(exclude={"available_organizations": {"__all__": {"capabilities"}}}),
        media_type="application/json", headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/auth/session:logout",
    operation_id="logoutSession",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        204: {
            "description": "Session is revoked or was already revoked.",
            "headers": NO_STORE_RESPONSE_HEADERS,
        },
        401: PROBLEM_RESPONSES[401],
    },
)
def logout_session(
    token: PresentedBearerToken,
    response: Response,
    service: AccessServiceDependency,
) -> None:
    _no_store(response)
    service.logout(
        token,
        request_id=current_request_context().request_id,
    )


@router.get(
    "/account/sessions",
    operation_id="listOwnSessions",
    response_model=OwnSessionList,
    responses={200: {"headers": NO_STORE_RESPONSE_HEADERS}, 401: PROBLEM_RESPONSES[401]},
)
def list_own_sessions(
    token: PresentedBearerToken,
    response: Response,
    _: VerifiedAuth,
    service: AccessServiceDependency,
) -> OwnSessionList:
    _no_store(response)
    return service.list_own_sessions(token, request_id=current_request_context().request_id)


@router.delete(
    "/account/sessions/{session_id}",
    operation_id="revokeOtherOwnSession",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        204: {
            "description": "The selected other session is no longer active for this account.",
            "headers": NO_STORE_RESPONSE_HEADERS,
        },
        401: PROBLEM_RESPONSES[401],
        409: PROBLEM_RESPONSES[409],
        422: PROBLEM_RESPONSES[422],
    },
)
def revoke_other_own_session(
    session_id: UUID,
    token: PresentedBearerToken,
    response: Response,
    _: VerifiedAuth,
    service: AccessServiceDependency,
) -> None:
    service.revoke_other_session(
        token, target_id=str(session_id), request_id=current_request_context().request_id
    )
    _no_store(response)


@router.get(
    "/account/profile",
    operation_id="getOwnAccountProfile",
    response_model=AccountSettings,
    responses={
        200: {
            "description": "Current account settings.",
            "headers": ACCOUNT_RESPONSE_HEADERS,
        },
        401: PROBLEM_RESPONSES[401],
    },
)
def get_own_account_profile(
    request: Request,
    response: Response,
    _: VerifiedAuth,
    service: AccessServiceDependency,
) -> AccountSettings:
    _no_store(response)
    result = service.get_account_settings(
        _bearer_token(request),
        request_id=current_request_context().request_id,
    )
    response.headers["ETag"] = result.profile.etag
    return result


@router.get(
    "/account/access-overview",
    operation_id="getOwnAccountAccessOverview",
    response_model=AccountAccessOverview,
    responses={401: PROBLEM_RESPONSES[401]},
)
def get_own_account_access_overview(
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
) -> AccountAccessOverview:
    _no_store(response)
    return service.account_access_overview(auth=auth)


@router.post(
    "/account/organization-membership-requests",
    operation_id="createOrganizationMembershipRequest",
    response_model=AccountAccessRequest,
    status_code=status.HTTP_201_CREATED,
    responses=PROBLEM_RESPONSES,
)
def create_organization_membership_request(
    command: OrganizationMembershipRequestCreate,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    idempotency_key: IdempotencyKey,
) -> AccountAccessRequest:
    _no_store(response)
    return service.create_organization_membership_request(
        auth=auth,
        command=command,
        idempotency_key=idempotency_key,
        request_id=current_request_context().request_id,
    )


@router.post(
    "/account/organization-membership-requests/{access_request_id}:withdraw",
    operation_id="withdrawOrganizationMembershipRequest",
    response_model=AccountAccessRequest,
    responses=PROBLEM_RESPONSES,
)
def withdraw_organization_membership_request(
    access_request_id: UUID,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    idempotency_key: IdempotencyKey,
) -> AccountAccessRequest:
    _no_store(response)
    return service.withdraw_organization_membership_request(
        auth=auth,
        access_request_id=str(access_request_id),
        idempotency_key=idempotency_key,
        request_id=current_request_context().request_id,
    )


@router.patch(
    "/account/profile",
    operation_id="updateOwnAccountProfile",
    response_model=AccountSettings,
    responses={
        200: {
            "description": "Updated account settings.",
            "headers": ACCOUNT_RESPONSE_HEADERS,
        },
        401: PROBLEM_RESPONSES[401],
        409: PROBLEM_RESPONSES[409],
        412: {
            "description": "The supplied account version is stale.",
            "content": {
                "application/problem+json": {
                    "schema": {"$ref": "#/components/schemas/ProblemDetails"}
                }
            },
        },
        422: PROBLEM_RESPONSES[422],
    },
)
def update_own_account_profile(
    request: Request,
    command: AccountProfileUpdate,
    response: Response,
    _: VerifiedAuth,
    service: AccessServiceDependency,
    if_match: IfMatch,
    idempotency_key: IdempotencyKey,
) -> AccountSettings:
    _no_store(response)
    result = service.update_account_profile(
        _bearer_token(request),
        command,
        if_match=if_match,
        idempotency_key=idempotency_key,
        request_id=current_request_context().request_id,
    )
    response.headers["ETag"] = result.profile.etag
    return result


@router.post(
    "/account/password:change",
    operation_id="changeOwnAccountPassword",
    response_model=PasswordChangeResult,
    responses={
        200: {
            "description": "Password changed and other sessions revoked.",
            "headers": ACCOUNT_RESPONSE_HEADERS,
        },
        401: PROBLEM_RESPONSES[401],
        409: PROBLEM_RESPONSES[409],
        412: {
            "description": "The supplied account version is stale.",
            "content": {
                "application/problem+json": {
                    "schema": {"$ref": "#/components/schemas/ProblemDetails"}
                }
            },
        },
        422: PROBLEM_RESPONSES[422],
        429: PROBLEM_RESPONSES[429],
    },
)
def change_own_account_password(
    request: Request,
    command: PasswordChangeCommand,
    response: Response,
    _: VerifiedAuth,
    service: AccessServiceDependency,
    if_match: IfMatch,
    idempotency_key: IdempotencyKey,
) -> PasswordChangeResult:
    _no_store(response)
    result = service.change_password(
        _bearer_token(request),
        command,
        if_match=if_match,
        idempotency_key=idempotency_key,
        request_id=current_request_context().request_id,
    )
    response.headers["ETag"] = result.account.profile.etag
    return result


@router.get(
    "/account/notifications/unread-count",
    operation_id="getAccountNotificationUnreadCount",
    response_model=AccountNotificationUnreadCount,
    responses={
        200: {
            "description": "Unread notifications for the verified account only.",
            "headers": NO_STORE_RESPONSE_HEADERS,
        },
        401: PROBLEM_RESPONSES[401],
    },
)
def get_account_notification_unread_count(
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
) -> AccountNotificationUnreadCount:
    _no_store(response)
    return service.notification_unread_count(auth=auth)


@router.get(
    "/account/notifications",
    operation_id="listAccountNotifications",
    response_model=AccountNotificationPage,
    responses={
        200: {
            "description": "Recipient-scoped notification page, newest first.",
            "headers": NO_STORE_RESPONSE_HEADERS,
        },
        400: PROBLEM_RESPONSES[422],
        401: PROBLEM_RESPONSES[401],
        422: PROBLEM_RESPONSES[422],
    },
)
def list_account_notifications(
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    state: Annotated[AccountNotificationState | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=16, max_length=16_384)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> AccountNotificationPage:
    _no_store(response)
    return service.notifications(auth=auth, state=state, cursor=cursor, limit=limit)


@router.post(
    "/account/notifications/{notification_id}:read",
    operation_id="markAccountNotificationRead",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        204: {
            "description": "Notification is marked read, or was already read.",
            "headers": NO_STORE_RESPONSE_HEADERS,
        },
        401: PROBLEM_RESPONSES[401],
        404: {
            "description": "The notification is absent or belongs to another account.",
            "content": {
                "application/problem+json": {
                    "schema": {"$ref": "#/components/schemas/ProblemDetails"}
                }
            },
        },
    },
)
def mark_account_notification_read(
    notification_id: UUID,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
) -> None:
    _no_store(response)
    service.mark_notification_read(
        auth=auth,
        notification_id=str(notification_id),
        request_id=current_request_context().request_id,
    )


router.include_router(_governance_router)
router.include_router(_admin_router)
router.include_router(_requests_router)
