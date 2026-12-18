"""Platform managed-account administration endpoints."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Response, status

from hc_data_platform.core.context import current_request_context

from ..access_models import (
    AccountStatus,
)
from ..admin_accounts import (
    ManagedAccount,
    ManagedAccountCreate,
    ManagedAccountPage,
    ManagedAccountPasswordReset,
    ManagedAccountPasswordResetResult,
    ManagedAccountRoleUpdate,
    ManagedAccountState,
    PlatformAccountRole,
)
from ..http import VerifiedAuth
from .router_support import (
    ACCOUNT_ADMIN_CREATE_PROBLEM_RESPONSES,
    MANAGED_ACCOUNT_DELETE_RESPONSES,
    MANAGED_ACCOUNT_MUTATION_RESPONSES,
    NO_STORE_RESPONSE_HEADERS,
    PROBLEM_RESPONSES,
    READ_SCOPE_PROBLEM_RESPONSES,
    AccessServiceDependency,
    AdminAccountServiceDependency,
    IfMatch,
    _no_store,
)

router = APIRouter()


@router.get(
    "/platform/accounts",
    operation_id="listPlatformAccounts",
    response_model=ManagedAccountPage,
    responses=READ_SCOPE_PROBLEM_RESPONSES,
)
def list_platform_accounts(
    response: Response,
    auth: VerifiedAuth,
    service: AdminAccountServiceDependency,
    query: Annotated[str | None, Query(max_length=128)] = None,
    state: ManagedAccountState | None = None,
    role: PlatformAccountRole | None = None,
    page: Annotated[int, Query(ge=1, le=100_000)] = 1,
    page_size: Annotated[int, Query(ge=10, le=100)] = 20,
) -> ManagedAccountPage:
    _no_store(response)
    return service.list_accounts(
        auth=auth,
        query=query,
        state=state,
        role=role,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/platform/accounts",
    operation_id="createPlatformAccount",
    response_model=ManagedAccount,
    status_code=status.HTTP_201_CREATED,
    responses=ACCOUNT_ADMIN_CREATE_PROBLEM_RESPONSES,
)
def create_platform_account(
    command: ManagedAccountCreate,
    response: Response,
    auth: VerifiedAuth,
    service: AdminAccountServiceDependency,
) -> ManagedAccount:
    _no_store(response)
    return service.create_account(
        auth=auth,
        command=command,
        request_id=current_request_context().request_id,
    )


@router.post(
    "/platform/accounts/{principal_id}:disable",
    operation_id="disablePlatformAccount",
    response_model=ManagedAccount,
    responses=MANAGED_ACCOUNT_MUTATION_RESPONSES,
)
def disable_platform_account(
    principal_id: UUID,
    response: Response,
    auth: VerifiedAuth,
    service: AdminAccountServiceDependency,
    if_match: IfMatch,
) -> ManagedAccount:
    _no_store(response)
    return service.set_status(
        auth=auth,
        principal_id=str(principal_id),
        target_status=AccountStatus.DISABLED,
        if_match=if_match,
        request_id=current_request_context().request_id,
    )


@router.post(
    "/platform/accounts/{principal_id}:enable",
    operation_id="enablePlatformAccount",
    response_model=ManagedAccount,
    responses=MANAGED_ACCOUNT_MUTATION_RESPONSES,
)
def enable_platform_account(
    principal_id: UUID,
    response: Response,
    auth: VerifiedAuth,
    service: AdminAccountServiceDependency,
    if_match: IfMatch,
) -> ManagedAccount:
    _no_store(response)
    return service.set_status(
        auth=auth,
        principal_id=str(principal_id),
        target_status=AccountStatus.ACTIVE,
        if_match=if_match,
        request_id=current_request_context().request_id,
    )


@router.post(
    "/platform/accounts/{principal_id}:role",
    operation_id="setPlatformAccountRole",
    response_model=ManagedAccount,
    responses=MANAGED_ACCOUNT_MUTATION_RESPONSES,
)
def set_platform_account_role(
    principal_id: UUID,
    command: ManagedAccountRoleUpdate,
    response: Response,
    auth: VerifiedAuth,
    service: AdminAccountServiceDependency,
    if_match: IfMatch,
) -> ManagedAccount:
    _no_store(response)
    return service.set_role(
        auth=auth,
        principal_id=str(principal_id),
        command=command,
        if_match=if_match,
        request_id=current_request_context().request_id,
    )


@router.post(
    "/platform/accounts/{principal_id}:reset-password",
    operation_id="resetPlatformAccountPassword",
    response_model=ManagedAccountPasswordResetResult,
    responses=MANAGED_ACCOUNT_MUTATION_RESPONSES,
)
def reset_platform_account_password(
    principal_id: UUID,
    command: ManagedAccountPasswordReset,
    response: Response,
    auth: VerifiedAuth,
    service: AdminAccountServiceDependency,
    if_match: IfMatch,
) -> ManagedAccountPasswordResetResult:
    _no_store(response)
    return service.reset_password(
        auth=auth,
        principal_id=str(principal_id),
        command=command,
        if_match=if_match,
        request_id=current_request_context().request_id,
    )


@router.delete(
    "/platform/accounts/{principal_id}",
    operation_id="deletePlatformAccount",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=MANAGED_ACCOUNT_DELETE_RESPONSES,
)
def delete_platform_account(
    principal_id: UUID,
    response: Response,
    auth: VerifiedAuth,
    service: AdminAccountServiceDependency,
    if_match: IfMatch,
) -> None:
    _no_store(response)
    service.delete_account(
        auth=auth,
        principal_id=str(principal_id),
        if_match=if_match,
        request_id=current_request_context().request_id,
    )


@router.post(
    "/platform/accounts/{principal_id}:unlock",
    operation_id="unlockPlatformAccount",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        204: {
            "description": (
                "The active temporary lock was cleared, or the account was already unlocked."
            ),
            "headers": NO_STORE_RESPONSE_HEADERS,
        },
        401: PROBLEM_RESPONSES[401],
        403: PROBLEM_RESPONSES[403],
        422: PROBLEM_RESPONSES[422],
    },
)
def unlock_platform_account(
    principal_id: UUID,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
) -> None:
    _no_store(response)
    service.unlock_account(
        auth=auth,
        principal_id=str(principal_id),
        request_id=current_request_context().request_id,
    )
