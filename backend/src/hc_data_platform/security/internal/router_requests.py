"""Project membership, capability request, and access audit endpoints."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Response, status

from hc_data_platform.core.context import current_request_context

from ..access_models import (
    AccessAuditEventList,
    AccessDecisionCommand,
    AccessRequestStatus,
    CapabilityRequest,
    CapabilityRequestCreate,
    CapabilityRequestList,
    MembershipRequest,
    MembershipRequestCreate,
    MembershipRequestList,
)
from ..access_service import AccessService
from ..http import VerifiedAuth
from .router_support import (
    PROBLEM_RESPONSES,
    READ_SCOPE_PROBLEM_RESPONSES,
    AccessServiceDependency,
    IdempotencyKey,
    _no_store,
)

router = APIRouter()


@router.post(
    "/organizations/{organization_id}/projects/{project_id}/membership-requests",
    operation_id="createMembershipRequest",
    response_model=MembershipRequest,
    status_code=status.HTTP_201_CREATED,
    responses=PROBLEM_RESPONSES,
)
def create_membership_request(
    organization_id: str,
    project_id: str,
    command: MembershipRequestCreate,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    idempotency_key: IdempotencyKey,
) -> MembershipRequest:
    _no_store(response)
    return service.create_membership_request(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        command=command,
        idempotency_key=idempotency_key,
        request_id=current_request_context().request_id,
    )


@router.get(
    "/organizations/{organization_id}/projects/{project_id}/membership-requests",
    operation_id="listMembershipRequests",
    response_model=MembershipRequestList,
    responses=READ_SCOPE_PROBLEM_RESPONSES,
)
def list_membership_requests(
    organization_id: str,
    project_id: str,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
) -> MembershipRequestList:
    _no_store(response)
    return service.list_membership_requests(
        auth=auth, organization_id=organization_id, project_id=project_id
    )


@router.get(
    "/organizations/{organization_id}/projects/{project_id}/membership-requests/{access_request_id}",
    operation_id="getMembershipRequest",
    response_model=MembershipRequest,
    responses=READ_SCOPE_PROBLEM_RESPONSES,
)
def get_membership_request(
    organization_id: str,
    project_id: str,
    access_request_id: UUID,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
) -> MembershipRequest:
    _no_store(response)
    return service.get_membership_request(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        access_request_id=str(access_request_id),
    )


def _membership_decision(
    *,
    response: Response,
    organization_id: str,
    project_id: str,
    access_request_id: str,
    command: AccessDecisionCommand,
    auth: VerifiedAuth,
    service: AccessService,
    idempotency_key: str,
    target_status: AccessRequestStatus,
) -> MembershipRequest:
    _no_store(response)
    return service.decide_membership_request(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        access_request_id=access_request_id,
        target_status=target_status,
        command=command,
        idempotency_key=idempotency_key,
        request_id=current_request_context().request_id,
    )


@router.post(
    "/organizations/{organization_id}/projects/{project_id}/membership-requests/{access_request_id}:approve",
    operation_id="approveMembershipRequest",
    response_model=MembershipRequest,
    responses=PROBLEM_RESPONSES,
)
def approve_membership_request(
    organization_id: str,
    project_id: str,
    access_request_id: UUID,
    command: AccessDecisionCommand,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    idempotency_key: IdempotencyKey,
) -> MembershipRequest:
    return _membership_decision(
        response=response,
        organization_id=organization_id,
        project_id=project_id,
        access_request_id=str(access_request_id),
        command=command,
        auth=auth,
        service=service,
        idempotency_key=idempotency_key,
        target_status=AccessRequestStatus.APPROVED,
    )


@router.post(
    "/organizations/{organization_id}/projects/{project_id}/membership-requests/{access_request_id}:reject",
    operation_id="rejectMembershipRequest",
    response_model=MembershipRequest,
    responses=PROBLEM_RESPONSES,
)
def reject_membership_request(
    organization_id: str,
    project_id: str,
    access_request_id: UUID,
    command: AccessDecisionCommand,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    idempotency_key: IdempotencyKey,
) -> MembershipRequest:
    return _membership_decision(
        response=response,
        organization_id=organization_id,
        project_id=project_id,
        access_request_id=str(access_request_id),
        command=command,
        auth=auth,
        service=service,
        idempotency_key=idempotency_key,
        target_status=AccessRequestStatus.REJECTED,
    )


@router.post(
    "/organizations/{organization_id}/projects/{project_id}/membership-requests/{access_request_id}:revoke",
    operation_id="revokeMembershipRequest",
    response_model=MembershipRequest,
    responses=PROBLEM_RESPONSES,
)
def revoke_membership_request(
    organization_id: str,
    project_id: str,
    access_request_id: UUID,
    command: AccessDecisionCommand,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    idempotency_key: IdempotencyKey,
) -> MembershipRequest:
    return _membership_decision(
        response=response,
        organization_id=organization_id,
        project_id=project_id,
        access_request_id=str(access_request_id),
        command=command,
        auth=auth,
        service=service,
        idempotency_key=idempotency_key,
        target_status=AccessRequestStatus.REVOKED,
    )


@router.post(
    "/organizations/{organization_id}/projects/{project_id}/membership-requests/{access_request_id}:withdraw",
    operation_id="withdrawMembershipRequest",
    response_model=MembershipRequest,
    responses=PROBLEM_RESPONSES,
)
def withdraw_membership_request(
    organization_id: str,
    project_id: str,
    access_request_id: UUID,
    command: AccessDecisionCommand,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    idempotency_key: IdempotencyKey,
) -> MembershipRequest:
    _no_store(response)
    return service.withdraw_membership_request(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        access_request_id=str(access_request_id),
        command=command,
        idempotency_key=idempotency_key,
        request_id=current_request_context().request_id,
    )


@router.post(
    "/organizations/{organization_id}/projects/{project_id}/capability-requests",
    operation_id="createCapabilityRequest",
    response_model=CapabilityRequest,
    status_code=status.HTTP_201_CREATED,
    responses=PROBLEM_RESPONSES,
)
def create_capability_request(
    organization_id: str,
    project_id: str,
    command: CapabilityRequestCreate,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    idempotency_key: IdempotencyKey,
) -> CapabilityRequest:
    _no_store(response)
    return service.create_capability_request(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        command=command,
        idempotency_key=idempotency_key,
        request_id=current_request_context().request_id,
    )


@router.get(
    "/organizations/{organization_id}/projects/{project_id}/capability-requests",
    operation_id="listCapabilityRequests",
    response_model=CapabilityRequestList,
    responses=READ_SCOPE_PROBLEM_RESPONSES,
)
def list_capability_requests(
    organization_id: str,
    project_id: str,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
) -> CapabilityRequestList:
    _no_store(response)
    return service.list_capability_requests(
        auth=auth, organization_id=organization_id, project_id=project_id
    )


@router.get(
    "/organizations/{organization_id}/projects/{project_id}/capability-requests/{access_request_id}",
    operation_id="getCapabilityRequest",
    response_model=CapabilityRequest,
    responses=READ_SCOPE_PROBLEM_RESPONSES,
)
def get_capability_request(
    organization_id: str,
    project_id: str,
    access_request_id: UUID,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
) -> CapabilityRequest:
    _no_store(response)
    return service.get_capability_request(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        access_request_id=str(access_request_id),
    )


def _capability_decision(
    *,
    response: Response,
    organization_id: str,
    project_id: str,
    access_request_id: str,
    command: AccessDecisionCommand,
    auth: VerifiedAuth,
    service: AccessService,
    idempotency_key: str,
    target_status: AccessRequestStatus,
) -> CapabilityRequest:
    _no_store(response)
    return service.decide_capability_request(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        access_request_id=access_request_id,
        target_status=target_status,
        command=command,
        idempotency_key=idempotency_key,
        request_id=current_request_context().request_id,
    )


@router.post(
    "/organizations/{organization_id}/projects/{project_id}/capability-requests/{access_request_id}:approve",
    operation_id="approveCapabilityRequest",
    response_model=CapabilityRequest,
    responses=PROBLEM_RESPONSES,
)
def approve_capability_request(
    organization_id: str,
    project_id: str,
    access_request_id: UUID,
    command: AccessDecisionCommand,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    idempotency_key: IdempotencyKey,
) -> CapabilityRequest:
    return _capability_decision(
        response=response,
        organization_id=organization_id,
        project_id=project_id,
        access_request_id=str(access_request_id),
        command=command,
        auth=auth,
        service=service,
        idempotency_key=idempotency_key,
        target_status=AccessRequestStatus.APPROVED,
    )


@router.post(
    "/organizations/{organization_id}/projects/{project_id}/capability-requests/{access_request_id}:reject",
    operation_id="rejectCapabilityRequest",
    response_model=CapabilityRequest,
    responses=PROBLEM_RESPONSES,
)
def reject_capability_request(
    organization_id: str,
    project_id: str,
    access_request_id: UUID,
    command: AccessDecisionCommand,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    idempotency_key: IdempotencyKey,
) -> CapabilityRequest:
    return _capability_decision(
        response=response,
        organization_id=organization_id,
        project_id=project_id,
        access_request_id=str(access_request_id),
        command=command,
        auth=auth,
        service=service,
        idempotency_key=idempotency_key,
        target_status=AccessRequestStatus.REJECTED,
    )


@router.post(
    "/organizations/{organization_id}/projects/{project_id}/capability-requests/{access_request_id}:revoke",
    operation_id="revokeCapabilityRequest",
    response_model=CapabilityRequest,
    responses=PROBLEM_RESPONSES,
)
def revoke_capability_request(
    organization_id: str,
    project_id: str,
    access_request_id: UUID,
    command: AccessDecisionCommand,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    idempotency_key: IdempotencyKey,
) -> CapabilityRequest:
    return _capability_decision(
        response=response,
        organization_id=organization_id,
        project_id=project_id,
        access_request_id=str(access_request_id),
        command=command,
        auth=auth,
        service=service,
        idempotency_key=idempotency_key,
        target_status=AccessRequestStatus.REVOKED,
    )


@router.post(
    "/organizations/{organization_id}/projects/{project_id}/capability-requests/{access_request_id}:withdraw",
    operation_id="withdrawCapabilityRequest",
    response_model=CapabilityRequest,
    responses=PROBLEM_RESPONSES,
)
def withdraw_capability_request(
    organization_id: str,
    project_id: str,
    access_request_id: UUID,
    command: AccessDecisionCommand,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    idempotency_key: IdempotencyKey,
) -> CapabilityRequest:
    _no_store(response)
    return service.withdraw_capability_request(
        auth=auth,
        organization_id=organization_id,
        project_id=project_id,
        access_request_id=str(access_request_id),
        command=command,
        idempotency_key=idempotency_key,
        request_id=current_request_context().request_id,
    )


@router.get(
    "/organizations/{organization_id}/projects/{project_id}/access-audit-events",
    operation_id="listAccessAuditEvents",
    response_model=AccessAuditEventList,
    responses=READ_SCOPE_PROBLEM_RESPONSES,
)
def list_access_audit_events(
    organization_id: str,
    project_id: str,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
) -> AccessAuditEventList:
    _no_store(response)
    return service.list_audit_events(
        auth=auth, organization_id=organization_id, project_id=project_id
    )
