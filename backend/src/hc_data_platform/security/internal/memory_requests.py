"""In-memory membership and capability request workflow mixin."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, cast
from uuid import uuid4

from hc_data_platform.core.errors import problem

from ..access_models import (
    AccessAuditEvent,
    AccessRequestStatus,
    AccountAccessOverview,
    AccountAccessRequest,
    AccountNotificationKind,
    AccountNotificationResourceType,
    AccountOrganizationMembership,
    AccountProjectMembership,
    CapabilityRequest,
    MembershipRequest,
)
from ..access_repository import (
    DELIVERY_GRANTS,
    _account_principal_required,
    _not_found,
    _now,
    _organization_membership_required,
    _transition_conflict,
    can_approve_delivery,
    can_manage_project,
    check_grant_decision,
    require_independent_approval,
    require_project_manager,
    validate_transfer,
)
from ..auth import AuthContext


class _MemoryRequestsMixin:
    def list_organization_memberships(
        self, *, principal_id: str
    ) -> tuple[AccountOrganizationMembership, ...]:
        with self._lock:
            organization_ids = {
                organization_id
                for member_id, organization_id in self._organization_memberships
                if member_id == principal_id
            }
            # Older project grants predate the separate organization relationship.
            organization_ids.update(
                organization_id
                for member_id, organization_id, _ in self._memberships
                if member_id == principal_id
            )
            return tuple(
                AccountOrganizationMembership(
                    organization_id=organization_id,
                    organization_name=self._organization_names.get(organization_id,organization_id),
                )
                for organization_id in sorted(organization_ids)
            )

    def account_access_overview(self, *, principal_id: str) -> AccountAccessOverview:
        with self._lock:
            organizations = self.list_organization_memberships(principal_id=principal_id)
            projects = tuple(
                AccountProjectMembership(
                    organization_id=organization_id,
                    organization_name=self._organization_names.get(organization_id,organization_id),
                    project_id=project_id,
                    project_name=self._project_names.get((organization_id,project_id),project_id),
                )
                for member_id, organization_id, project_id in sorted(self._memberships)
                if member_id == principal_id
            )
            requests = [
                item
                for item in self._organization_membership_requests.values()
                if self._organization_request_owners.get(item.request_id) == principal_id
            ]
            requests.extend(
                AccountAccessRequest(
                    request_id=item.request_id,
                    kind="PROJECT",
                    organization_id=item.organization_id,
                    project_id=item.project_id,
                    status=item.status,
                    reason=item.reason,
                    created_at=item.created_at,
                    updated_at=item.updated_at,
                    revision=item.revision,
                )
                for item in self._membership_requests.values()
                if item.requester_id == principal_id
            )
            requests.extend(
                AccountAccessRequest(
                    request_id=item.request_id,
                    kind="CAPABILITY",
                    organization_id=item.organization_id,
                    project_id=item.project_id,
                    capability_keys=item.capability_keys,
                    expires_at=item.expires_at, resource_id=item.resource_id, replaces_request_id=item.replaces_request_id,
                    status=item.status,
                    reason=item.reason,
                    created_at=item.created_at,
                    updated_at=item.updated_at,
                    revision=item.revision,
                )
                for item in self._capability_requests.values()
                if item.requester_id == principal_id
            )
            ordered = tuple(
                sorted(requests, key=lambda item: (item.created_at, item.request_id), reverse=True)
            )
            return AccountAccessOverview(
                organizations=organizations,
                projects=projects,
                requests=ordered,
                pending_request_count=sum(
                    item.status is AccessRequestStatus.PENDING for item in ordered
                ),
            )

    def create_organization_membership_request(
        self,
        *,
        auth: AuthContext,
        organization_id_or_join_code: str,
        reason: str,
        idempotency_key: str,
        request_id: str,
    ) -> AccountAccessRequest:
        payload = {
            "organization_id_or_join_code": organization_id_or_join_code,
            "reason": reason,
        }
        with self._lock:
            if auth.subject_id not in self._accounts:
                raise _account_principal_required()
            repeated = self._repeat(
                auth.subject_id, "organization-membership.create", idempotency_key, payload
            )
            if repeated is not None:
                return self._organization_membership_requests[repeated]
            organization_id = next((o for o,code in self._join_codes.items() if code==organization_id_or_join_code), None)
            if organization_id is None and organization_id_or_join_code not in self._disabled_id_applications:
                organization_id = organization_id_or_join_code
            if organization_id not in self._organization_names or (organization_id,"") in self._retired:
                raise _not_found("organization")
            if (auth.subject_id, organization_id) in self._organization_memberships:
                raise problem(
                    status=409,
                    code="ORGANIZATION_MEMBERSHIP_ALREADY_ACTIVE",
                    title="Organization membership already active",
                    detail="The principal is already a member of this organization.",
                )
            if any(
                item.organization_id == organization_id
                and item.status is AccessRequestStatus.PENDING
                and self._organization_request_owners.get(item.request_id) == auth.subject_id
                for item in self._organization_membership_requests.values()
            ):
                raise problem(
                    status=409,
                    code="ORGANIZATION_MEMBERSHIP_REQUEST_ALREADY_PENDING",
                    title="Organization membership request already pending",
                    detail="A pending membership request already exists for this organization.",
                )
            timestamp = _now()
            item = AccountAccessRequest(
                request_id=str(uuid4()),
                kind="ORGANIZATION",
                organization_id=organization_id,
                status=AccessRequestStatus.PENDING,
                reason=reason,
                created_at=timestamp,
                updated_at=timestamp,
                revision=1,
            )
            # AccountAccessRequest is a public projection; requester ownership is keyed here.
            self._organization_membership_requests[item.request_id] = item
            self._organization_request_owners[item.request_id] = auth.subject_id
            self._remember(
                auth.subject_id,
                "organization-membership.create",
                idempotency_key,
                payload,
                item.request_id,
            )
            self._append_audit(
                scope_kind="PLATFORM",
                organization_id=organization_id,
                project_id=None,
                actor_id=auth.subject_id,
                action="access.organization-membership.requested",
                resource_type="organization_membership_request",
                resource_id=item.request_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"status": item.status.value, "requester_id": auth.subject_id},
            )
            return item

    def decide_organization_membership_request(
        self,
        *,
        auth: AuthContext,
        access_request_id: str,
        target_status: AccessRequestStatus,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> AccountAccessRequest:
        if target_status not in {
            AccessRequestStatus.APPROVED,
            AccessRequestStatus.REJECTED,
            AccessRequestStatus.REVOKED,
        }:
            raise ValueError("unsupported organization membership transition")
        payload = {
            "request_id": access_request_id,
            "status": target_status.value,
            "reason": reason,
        }
        with self._lock:
            from ..governance import denied
            obj=self._organization_membership_requests.get(access_request_id)
            if not auth.is_platform_admin and (obj is None or (auth.subject_id,obj.organization_id) not in self._organization_admins):
                raise denied()
            repeated = self._repeat(
                auth.subject_id, "organization-membership.decide", idempotency_key, payload
            )
            if repeated is not None:
                return self._organization_membership_requests[repeated]
            item = self._organization_membership_requests.get(access_request_id)
            if item is None:
                raise _not_found("organization_membership_request")
            owner_id = self._organization_request_owners.get(item.request_id)
            if owner_id is None:
                raise _not_found("organization_membership_request")
            if target_status is AccessRequestStatus.REVOKED and (owner_id,item.organization_id) in self._organization_admins and not auth.is_platform_admin:
                raise denied()
            require_independent_approval(auth, owner_id, target_status)
            expected = (
                AccessRequestStatus.APPROVED
                if target_status is AccessRequestStatus.REVOKED
                else AccessRequestStatus.PENDING
            )
            if item.status is not target_status and item.status is not expected:
                raise _transition_conflict(item.status)
            updated = (
                item
                if item.status is target_status
                else item.model_copy(
                    update={
                        "status": target_status,
                        "updated_at": _now(),
                        "revision": item.revision + 1,
                    }
                )
            )
            self._organization_membership_requests[item.request_id] = updated
            if target_status is AccessRequestStatus.APPROVED:
                self._organization_memberships.add((owner_id, item.organization_id))
                self._bump_revision(owner_id)
            elif target_status is AccessRequestStatus.REVOKED:
                self._organization_admins.discard((owner_id,item.organization_id))
                self._direct_project_grants={k:v for k,v in self._direct_project_grants.items() if k[:2]!=(owner_id,item.organization_id)}
                self._project_admins={k for k in self._project_admins if k[:2]!=(owner_id,item.organization_id)}
                self._organization_memberships.discard((owner_id, item.organization_id))
                revoked_projects = {
                    project_id
                    for member_id, organization_id, project_id in self._memberships
                    if member_id == owner_id and organization_id == item.organization_id
                }
                self._memberships = {
                    membership
                    for membership in self._memberships
                    if not (membership[0] == owner_id and membership[1] == item.organization_id)
                }
                for project_id in revoked_projects:
                    self._revoke_capability_requests(
                        owner_id, item.organization_id, project_id, auth.subject_id
                    )
                self._bump_revision(owner_id)
            self._remember(
                auth.subject_id,
                "organization-membership.decide",
                idempotency_key,
                payload,
                item.request_id,
            )
            return updated

    def withdraw_organization_membership_request(
        self,
        *,
        auth: AuthContext,
        access_request_id: str,
        idempotency_key: str,
        request_id: str,
    ) -> AccountAccessRequest:
        payload = {"request_id": access_request_id}
        with self._lock:
            repeated = self._repeat(
                auth.subject_id, "organization-membership.withdraw", idempotency_key, payload
            )
            if repeated is not None:
                return self._organization_membership_requests[repeated]
            item = self._organization_membership_requests.get(access_request_id)
            if (
                item is None
                or self._organization_request_owners.get(item.request_id) != auth.subject_id
            ):
                raise _not_found("organization_membership_request")
            if item.status is not AccessRequestStatus.PENDING:
                raise _transition_conflict(item.status)
            updated = item.model_copy(
                update={
                    "status": AccessRequestStatus.WITHDRAWN,
                    "updated_at": _now(),
                    "revision": item.revision + 1,
                }
            )
            self._organization_membership_requests[item.request_id] = updated
            self._remember(
                auth.subject_id,
                "organization-membership.withdraw",
                idempotency_key,
                payload,
                item.request_id,
            )
            self._append_audit(
                scope_kind="PLATFORM",
                organization_id=item.organization_id,
                project_id=None,
                actor_id=auth.subject_id,
                action="access.organization-membership.withdrawn",
                resource_type="organization_membership_request",
                resource_id=item.request_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"status": updated.status.value},
            )
            return updated

    def create_membership_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> MembershipRequest:
        payload = {
            "organization_id": organization_id,
            "project_id": project_id,
            "reason": reason,
        }
        with self._lock:
            if auth.subject_id not in self._accounts:
                raise _account_principal_required()
            repeated = self._repeat(auth.subject_id, "membership.create", idempotency_key, payload)
            if repeated is not None:
                return self._membership_requests[repeated]
            if (auth.subject_id, organization_id) not in self._organization_memberships:
                raise _organization_membership_required()
            if (auth.subject_id, organization_id, project_id) in self._memberships:
                raise problem(
                    status=409,
                    code="MEMBERSHIP_ALREADY_ACTIVE",
                    title="Membership already active",
                    detail="The principal is already a member of this project.",
                )
            if any(
                item.organization_id == organization_id
                and item.project_id == project_id
                and item.requester_id == auth.subject_id
                and item.status is AccessRequestStatus.PENDING
                for item in self._membership_requests.values()
            ):
                raise problem(
                    status=409,
                    code="MEMBERSHIP_REQUEST_ALREADY_PENDING",
                    title="Membership request already pending",
                    detail="A pending membership request already exists for this project.",
                )
            timestamp = _now()
            item = MembershipRequest(
                request_id=str(uuid4()),
                organization_id=organization_id,
                project_id=project_id,
                requester_id=auth.subject_id,
                status=AccessRequestStatus.PENDING,
                reason=reason,
                created_at=timestamp,
                updated_at=timestamp,
                revision=1,
            )
            self._membership_requests[item.request_id] = item
            self._remember(
                auth.subject_id, "membership.create", idempotency_key, payload, item.request_id
            )
            self._audit_request(item, auth.subject_id, "access.membership.requested", request_id)
            return item

    def list_membership_requests(
        self, *, auth: AuthContext, organization_id: str, project_id: str
    ) -> tuple[MembershipRequest, ...]:
        with self._lock:
            manager = can_manage_project(auth, project_id, organization_id)
            return tuple(
                sorted(
                    (
                        item
                        for item in self._membership_requests.values()
                        if item.organization_id == organization_id
                        and item.project_id == project_id
                        and (manager or item.requester_id == auth.subject_id)
                    ),
                    key=lambda item: (item.created_at, item.request_id),
                    reverse=True,
                )
            )

    def get_membership_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
    ) -> MembershipRequest:
        with self._lock:
            item = self._membership_requests.get(access_request_id)
            if (
                item is None
                or item.organization_id != organization_id
                or item.project_id != project_id
            ):
                raise _not_found("membership_request")
            if item.requester_id != auth.subject_id and not can_manage_project(
                auth, project_id, organization_id
            ):
                raise _not_found("membership_request")
            return item

    def _decide_project_request(
        self,
        *,
        store: dict[str, Any],
        operation: str,
        resource_kind: str,
        audit_prefix: str,
        notify_prefix: str,
        audit_fn: Any,
        precheck: Callable[[Any], None],
        before_save: Callable[[Any], None],
        after_save: Callable[[Any], None],
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
        target_status: AccessRequestStatus,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> Any:
        expected = (
            AccessRequestStatus.APPROVED
            if target_status is AccessRequestStatus.REVOKED
            else AccessRequestStatus.PENDING
        )
        payload = {
            "organization_id": organization_id,
            "request_id": access_request_id,
            "status": target_status.value,
            "reason": reason,
        }
        with self._lock:
            repeated = self._repeat(auth.subject_id, operation, idempotency_key, payload)
            if repeated is not None:
                return store[repeated]
            item = store.get(access_request_id)
            if item is None or item.organization_id != organization_id or item.project_id != project_id:
                raise _not_found(resource_kind)
            precheck(item)
            if item.status is target_status:
                self._remember(auth.subject_id, operation, idempotency_key, payload, item.request_id)
                return item
            if item.status is not expected:
                raise _transition_conflict(item.status)
            before_save(item)
            updated = item.model_copy(
                update={
                    "status": target_status,
                    "decided_by": auth.subject_id,
                    "decision_reason": reason,
                    "updated_at": _now(),
                    "revision": item.revision + 1,
                }
            )
            store[item.request_id] = updated
            after_save(item)
            self._remember(auth.subject_id, operation, idempotency_key, payload, item.request_id)
            action = {
                AccessRequestStatus.APPROVED: f"{audit_prefix}.approved",
                AccessRequestStatus.REJECTED: f"{audit_prefix}.rejected",
                AccessRequestStatus.REVOKED: f"{audit_prefix}.revoked",
            }[target_status]
            audit_fn(updated, auth.subject_id, action, request_id)
            kind_name = f"{notify_prefix}_{target_status.value}"
            self._create_notification(
                recipient_id=updated.requester_id,
                organization_id=updated.organization_id,
                project_id=updated.project_id,
                resource_type=AccountNotificationResourceType.ACCESS_REQUEST,
                resource_id=updated.request_id,
                event_key=f"access-request:{kind_name}:{updated.request_id}",
                kind=AccountNotificationKind[kind_name],
            )
            return updated

    def decide_membership_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
        target_status: AccessRequestStatus,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> MembershipRequest:
        if target_status not in {AccessRequestStatus.APPROVED, AccessRequestStatus.REJECTED, AccessRequestStatus.REVOKED}:
            raise ValueError("unsupported manager transition")
        require_project_manager(auth, project_id, organization_id)

        def _precheck(item: MembershipRequest) -> None:
            if (
                target_status is AccessRequestStatus.REVOKED
                and (item.requester_id, organization_id, project_id) in self._project_admins
                and not auth.is_platform_admin
                and (auth.subject_id, organization_id) not in self._organization_admins
            ):
                from ..governance import denied
                raise denied()
            require_independent_approval(auth, item.requester_id, target_status, project_organization=organization_id)

        def _before_save(item: MembershipRequest) -> None:
            if target_status is AccessRequestStatus.APPROVED and (item.requester_id, organization_id) not in self._organization_memberships:
                raise _organization_membership_required()

        def _after_save(item: MembershipRequest) -> None:
            if target_status is AccessRequestStatus.APPROVED:
                self._memberships.add((item.requester_id, organization_id, project_id))
                self._bump_revision(item.requester_id)
            elif target_status is AccessRequestStatus.REVOKED:
                self._direct_project_grants.pop((item.requester_id, organization_id, project_id), None)
                self._project_admins.discard((item.requester_id, organization_id, project_id))
                self._memberships.discard((item.requester_id, organization_id, project_id))
                self._revoke_capability_requests(item.requester_id, organization_id, project_id, auth.subject_id)
                self._bump_revision(item.requester_id)

        return cast(
            MembershipRequest,
            self._decide_project_request(
                store=self._membership_requests, operation="membership.decide",
                resource_kind="membership_request", audit_prefix="access.membership",
                notify_prefix="MEMBERSHIP", audit_fn=self._audit_request,
                precheck=_precheck, before_save=_before_save, after_save=_after_save,
                auth=auth, organization_id=organization_id, project_id=project_id,
                access_request_id=access_request_id, target_status=target_status,
                reason=reason, idempotency_key=idempotency_key, request_id=request_id,
            ),
        )

    def _withdraw_project_request(
        self,
        *,
        store: dict[str, Any],
        operation: str,
        resource_kind: str,
        audit_action: str,
        audit_fn: Any,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> Any:
        payload = {
            "organization_id": organization_id,
            "request_id": access_request_id,
            "reason": reason,
        }
        with self._lock:
            repeated = self._repeat(auth.subject_id, operation, idempotency_key, payload)
            if repeated is not None:
                return store[repeated]
            item = store.get(access_request_id)
            if (
                item is None
                or item.organization_id != organization_id
                or item.project_id != project_id
                or item.requester_id != auth.subject_id
            ):
                raise _not_found(resource_kind)
            if item.status is AccessRequestStatus.WITHDRAWN:
                return item
            if item.status is not AccessRequestStatus.PENDING:
                raise _transition_conflict(item.status)
            updated = item.model_copy(
                update={
                    "status": AccessRequestStatus.WITHDRAWN,
                    "decision_reason": reason,
                    "updated_at": _now(),
                    "revision": item.revision + 1,
                }
            )
            store[item.request_id] = updated
            self._remember(auth.subject_id, operation, idempotency_key, payload, item.request_id)
            audit_fn(updated, auth.subject_id, audit_action, request_id)
            return updated

    def withdraw_membership_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> MembershipRequest:
        return cast(
            MembershipRequest,
            self._withdraw_project_request(
                store=self._membership_requests,
                operation="membership.withdraw",
                resource_kind="membership_request",
                audit_action="access.membership.withdrawn",
                audit_fn=self._audit_request,
                auth=auth,
                organization_id=organization_id,
                project_id=project_id,
                access_request_id=access_request_id,
                reason=reason,
                idempotency_key=idempotency_key,
                request_id=request_id,
            ),
        )

    def create_capability_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        capability_keys: tuple[str, ...],
        expires_at: datetime | None = None,
        resource_id: str | None = None,
        replaces_request_id: str | None = None,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> CapabilityRequest:
        payload = {
            "organization_id": organization_id,
            "project_id": project_id,
            "capability_keys": list(capability_keys),
            "expires_at": expires_at.isoformat() if expires_at else None,
            "resource_id": resource_id,
            "replaces_request_id": replaces_request_id,
            "reason": reason,
        }
        with self._lock:
            if auth.subject_id not in self._accounts:
                raise _account_principal_required()
            repeated = self._repeat(auth.subject_id, "capability.create", idempotency_key, payload)
            if repeated is not None:
                return self._capability_requests[repeated]
            timestamp = _now()
            item = CapabilityRequest(
                request_id=str(uuid4()),
                organization_id=organization_id,
                project_id=project_id,
                requester_id=auth.subject_id,
                capability_keys=capability_keys,
                expires_at=expires_at, resource_id=resource_id, replaces_request_id=replaces_request_id,
                status=AccessRequestStatus.PENDING,
                reason=reason,
                created_at=timestamp,
                updated_at=timestamp,
                revision=1,
            )
            self._capability_requests[item.request_id] = item
            self._remember(
                auth.subject_id, "capability.create", idempotency_key, payload, item.request_id
            )
            self._audit_capability(item, auth.subject_id, "access.capability.requested", request_id)
            return item

    def list_capability_requests(
        self, *, auth: AuthContext, organization_id: str, project_id: str
    ) -> tuple[CapabilityRequest, ...]:
        with self._lock:
            manager = can_manage_project(auth, project_id, organization_id)
            return tuple(
                sorted(
                    (
                        item
                        for item in self._capability_requests.values()
                        if item.organization_id == organization_id
                        and item.project_id == project_id
                        and (manager or item.requester_id == auth.subject_id or
                             (set(item.capability_keys) <= DELIVERY_GRANTS and can_approve_delivery(auth, project_id, organization_id)))
                    ),
                    key=lambda item: (item.created_at, item.request_id),
                    reverse=True,
                )
            )

    def get_capability_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
    ) -> CapabilityRequest:
        with self._lock:
            item = self._capability_requests.get(access_request_id)
            if (
                item is None
                or item.organization_id != organization_id
                or item.project_id != project_id
            ):
                raise _not_found("capability_request")
            if item.requester_id != auth.subject_id and not can_manage_project(
                auth, project_id, organization_id
            ) and not (set(item.capability_keys) <= DELIVERY_GRANTS and can_approve_delivery(auth, project_id, organization_id)):
                raise _not_found("capability_request")
            return item

    def decide_capability_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
        target_status: AccessRequestStatus,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> CapabilityRequest:
        if target_status not in {AccessRequestStatus.APPROVED, AccessRequestStatus.REJECTED, AccessRequestStatus.REVOKED}:
            raise ValueError("unsupported manager transition")
        if not can_approve_delivery(auth, project_id, organization_id):
            require_project_manager(auth, project_id, organization_id)

        def _before_save(item: CapabilityRequest) -> None:
            if target_status is AccessRequestStatus.APPROVED and item.replaces_request_id:
                previous = self._capability_requests.get(item.replaces_request_id)
                validate_transfer(auth, item, previous)
                assert previous is not None
                revoked = previous.model_copy(update={"status": AccessRequestStatus.REVOKED,
                    "decided_by": auth.subject_id, "decision_reason": f"Role transfer {item.request_id}",
                    "revision": previous.revision + 1, "updated_at": _now()})
                self._capability_requests[previous.request_id] = revoked
                self._audit_capability(revoked, auth.subject_id, "access.capability.revoked", request_id)

        def _after_save(item: CapabilityRequest) -> None:
            if target_status in {AccessRequestStatus.APPROVED, AccessRequestStatus.REVOKED}:
                self._bump_revision(item.requester_id)

        return cast(
            CapabilityRequest,
            self._decide_project_request(
                store=self._capability_requests, operation="capability.decide",
                resource_kind="capability_request", audit_prefix="access.capability",
                notify_prefix="CAPABILITY", audit_fn=self._audit_capability,
                precheck=lambda item: check_grant_decision(auth, item, target_status),
                before_save=_before_save, after_save=_after_save,
                auth=auth, organization_id=organization_id, project_id=project_id,
                access_request_id=access_request_id, target_status=target_status,
                reason=reason, idempotency_key=idempotency_key, request_id=request_id,
            ),
        )

    def withdraw_capability_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> CapabilityRequest:
        return cast(
            CapabilityRequest,
            self._withdraw_project_request(
                store=self._capability_requests,
                operation="capability.withdraw",
                resource_kind="capability_request",
                audit_action="access.capability.withdrawn",
                audit_fn=self._audit_capability,
                auth=auth,
                organization_id=organization_id,
                project_id=project_id,
                access_request_id=access_request_id,
                reason=reason,
                idempotency_key=idempotency_key,
                request_id=request_id,
            ),
        )

    def list_audit_events(
        self, *, auth: AuthContext, organization_id: str, project_id: str
    ) -> tuple[AccessAuditEvent, ...]:
        require_project_manager(auth, project_id, organization_id)
        with self._lock:
            return tuple(
                sorted(
                    (
                        event
                        for event in self._audit
                        if event.organization_id == organization_id
                        and event.project_id == project_id
                    ),
                    key=lambda event: (event.occurred_at, event.event_id),
                    reverse=True,
                )
            )
