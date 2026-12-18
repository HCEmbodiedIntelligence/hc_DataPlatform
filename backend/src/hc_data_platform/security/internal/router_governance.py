"""Organization and project directory governance endpoints."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Response

from hc_data_platform.core.context import current_request_context
from hc_data_platform.platform_ops.object_store_config import (
    ObjectStoreConfigurationStatus,
    ObjectStoreConfigurationUpdate,
)
from hc_data_platform.platform_ops.projects import PlatformProjectCreate
from hc_data_platform.platform_ops.router import (
    ObjectStoreConfigServiceDependency,
    _object_store_config_action,
)

from ..access_models import (
    AccessDecisionCommand,
    AccessRequestStatus,
    AccountAccessRequest,
)
from ..access_service import AccessService
from ..directory_changes import ArchivedScope, DirectoryChange, OrganizationCreate
from ..governance import (
    AdministratorChange,
    GovernanceDirectory,
    InboxEntry,
    ManagedMemberDetail,
    MemberEntry,
    MembershipRemoval,
    OrganizationEntry,
    ProjectEntry,
    ProjectPermissionChange,
    ProjectRoleChange,
    denied,
)
from ..http import VerifiedAuth
from .router_support import (
    PROBLEM_RESPONSES,
    AccessServiceDependency,
    IdempotencyKey,
    _no_store,
)

router = APIRouter()


def _organization_membership_decision(
    *,
    response: Response,
    access_request_id: str,
    target_status: AccessRequestStatus,
    command: AccessDecisionCommand,
    auth: VerifiedAuth,
    service: AccessService,
    idempotency_key: str,
) -> AccountAccessRequest:
    _no_store(response)
    return service.decide_organization_membership_request(
        auth=auth,
        access_request_id=access_request_id,
        target_status=target_status,
        command=command,
        idempotency_key=idempotency_key,
        request_id=current_request_context().request_id,
    )


def _managed_storage(auth,service,storage,organization_id):
    if not any(o.organization_id==organization_id and o.can_manage for o in service.governance_directory(auth).organizations):
        raise denied()
    return storage.for_organization(organization_id)


@router.get("/account/management-storage/{organization_id}", response_model=ObjectStoreConfigurationStatus, operation_id="getOrganizationStorage")
def get_organization_storage(organization_id:str,response:Response,auth:VerifiedAuth,service:AccessServiceDependency,
                             storage:ObjectStoreConfigServiceDependency,saved:bool=False):
    _no_store(response)
    scoped=_managed_storage(auth,service,storage,organization_id)
    return scoped.saved() if saved else scoped.current()


@router.put("/account/management-storage/{organization_id}", response_model=ObjectStoreConfigurationStatus, operation_id="setOrganizationStorage")
def set_organization_storage(organization_id:str,command:ObjectStoreConfigurationUpdate,response:Response,auth:VerifiedAuth,
                             service:AccessServiceDependency,storage:ObjectStoreConfigServiceDependency):
    _no_store(response)
    scoped=_managed_storage(auth,service,storage,organization_id)
    return _object_store_config_action(lambda:scoped.save(command,actor_id=auth.subject_id,request_id=current_request_context().request_id))


@router.get("/account/management-directory", response_model=GovernanceDirectory, operation_id="getManagementDirectory")
def management_directory(response: Response, auth: VerifiedAuth, service: AccessServiceDependency):
    _no_store(response)
    return service.governance_directory(auth)


@router.post("/account/organizations", response_model=OrganizationEntry, operation_id="createPersonalOrganization", status_code=201)
def create_personal_organization(command: OrganizationCreate, response: Response, auth: VerifiedAuth,
                                 service: AccessServiceDependency, idempotency_key: IdempotencyKey):
    _no_store(response)
    return service.create_personal_organization(auth, command, idempotency_key, current_request_context().request_id)


@router.post("/account/directory-changes", operation_id="changeManagementDirectory", status_code=204)
def change_directory(command: DirectoryChange, auth: VerifiedAuth, service: AccessServiceDependency, idempotency_key: IdempotencyKey):
    service.change_directory(auth, command, idempotency_key, current_request_context().request_id)
    return Response(status_code=204, headers={"Cache-Control":"private, no-store"})


@router.get("/account/archived-directory", response_model=list[ArchivedScope], operation_id="getArchivedDirectory")
def archived_directory(response: Response, auth: VerifiedAuth, service: AccessServiceDependency):
    _no_store(response)
    return service.archived_directory(auth)


@router.post("/account/managed-projects", response_model=ProjectEntry, operation_id="createManagedProject", status_code=201)
def create_managed_project(command: PlatformProjectCreate,response: Response,auth: VerifiedAuth,service: AccessServiceDependency):
    _no_store(response)
    return service.create_managed_project(auth,command,current_request_context().request_id)


@router.get(
    "/account/joinable-projects",
    response_model=list[ProjectEntry],
    operation_id="listJoinableProjects",
)
def joinable_projects(
    organization_id: str,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    principal_id: UUID | None = None,
):
    _no_store(response)
    return service.joinable_projects(
        auth, organization_id, str(principal_id) if principal_id else None
    )


@router.put(
    "/account/managed-members/{principal_id}/project-membership",
    status_code=204,
    operation_id="assignProjectMember",
)
def assign_project_member(
    principal_id: UUID,
    organization_id: str,
    project_id: str,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    idempotency_key: IdempotencyKey,
):
    service.assign_project_member(
        auth,
        organization_id,
        project_id,
        str(principal_id),
        idempotency_key,
        current_request_context().request_id,
    )
    return Response(status_code=204, headers={"Cache-Control": "private, no-store"})


@router.get("/account/managed-members", response_model=list[MemberEntry], operation_id="listManagedMembers")
def managed_members(organization_id: str, response: Response, auth: VerifiedAuth, service: AccessServiceDependency,
                    project_id: str | None = None, offset: Annotated[int, Query(ge=0)] = 0,
                    unassigned_only: bool = False):
    _no_store(response)
    return service.governance_members(auth, organization_id, project_id, offset, unassigned_only=unassigned_only)


@router.get("/account/management-inbox", response_model=list[InboxEntry], operation_id="listManagementInbox")
def management_inbox(organization_id: str, response: Response, auth: VerifiedAuth, service: AccessServiceDependency,
                     project_id: str | None = None, offset: Annotated[int, Query(ge=0)] = 0):
    _no_store(response)
    return service.governance_inbox(auth,organization_id,project_id,offset)


@router.post("/account/managed-members/{principal_id}:remove", status_code=204, operation_id="removeManagedMember")
def remove_managed_member(principal_id: UUID, command: MembershipRemoval, auth: VerifiedAuth, service: AccessServiceDependency):
    service.remove_managed_member(auth, str(principal_id), command, current_request_context().request_id)
    return Response(status_code=204, headers={"Cache-Control": "private, no-store"})


@router.get("/account/managed-members/{principal_id}", response_model=ManagedMemberDetail, operation_id="getManagedMemberDetail")
def get_managed_member_detail(principal_id: UUID, organization_id: str, response: Response, auth: VerifiedAuth,
                              service: AccessServiceDependency, project_id: str | None = None):
    _no_store(response)
    return service.managed_member_detail(auth,str(principal_id),organization_id,project_id)


@router.put("/account/managed-members/{principal_id}/roles", response_model=ManagedMemberDetail, operation_id="setManagedProjectRoles")
def set_managed_project_roles(principal_id: UUID, command: ProjectRoleChange, response: Response, auth: VerifiedAuth,
                              service: AccessServiceDependency):
    _no_store(response)
    return service.set_managed_roles(auth,str(principal_id),command,current_request_context().request_id)


@router.put("/account/managed-members/{principal_id}/permissions", response_model=ManagedMemberDetail,
            operation_id="setManagedProjectPermissions")
def set_managed_project_permissions(principal_id: UUID, command: ProjectPermissionChange, response: Response,
                                    auth: VerifiedAuth, service: AccessServiceDependency):
    _no_store(response)
    return service.set_managed_permissions(auth, str(principal_id), command, current_request_context().request_id)


@router.put("/account/managed-members/{principal_id}/administrator", response_model=MemberEntry, operation_id="setMembershipAdministrator")
def set_membership_administrator(principal_id: UUID, command: AdministratorChange, response: Response, auth: VerifiedAuth, service: AccessServiceDependency):
    _no_store(response)
    return service.change_administrator(auth,str(principal_id),command,current_request_context().request_id)


@router.post(
    "/organization-membership-requests/{access_request_id}:approve",
    operation_id="approveOrganizationMembershipRequest",
    response_model=AccountAccessRequest,
    responses=PROBLEM_RESPONSES,
)
def approve_organization_membership_request(
    access_request_id: UUID,
    command: AccessDecisionCommand,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    idempotency_key: IdempotencyKey,
) -> AccountAccessRequest:
    return _organization_membership_decision(
        response=response,
        access_request_id=str(access_request_id),
        target_status=AccessRequestStatus.APPROVED,
        command=command,
        auth=auth,
        service=service,
        idempotency_key=idempotency_key,
    )


@router.post(
    "/organization-membership-requests/{access_request_id}:reject",
    operation_id="rejectOrganizationMembershipRequest",
    response_model=AccountAccessRequest,
    responses=PROBLEM_RESPONSES,
)
def reject_organization_membership_request(
    access_request_id: UUID,
    command: AccessDecisionCommand,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    idempotency_key: IdempotencyKey,
) -> AccountAccessRequest:
    return _organization_membership_decision(
        response=response,
        access_request_id=str(access_request_id),
        target_status=AccessRequestStatus.REJECTED,
        command=command,
        auth=auth,
        service=service,
        idempotency_key=idempotency_key,
    )


@router.post(
    "/organization-membership-requests/{access_request_id}:revoke",
    operation_id="revokeOrganizationMembershipRequest",
    response_model=AccountAccessRequest,
    responses=PROBLEM_RESPONSES,
)
def revoke_organization_membership_request(
    access_request_id: UUID,
    command: AccessDecisionCommand,
    response: Response,
    auth: VerifiedAuth,
    service: AccessServiceDependency,
    idempotency_key: IdempotencyKey,
) -> AccountAccessRequest:
    return _organization_membership_decision(
        response=response,
        access_request_id=str(access_request_id),
        target_status=AccessRequestStatus.REVOKED,
        command=command,
        auth=auth,
        service=service,
        idempotency_key=idempotency_key,
    )
