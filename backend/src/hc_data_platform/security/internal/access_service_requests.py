"""AccessService governance, notification, and access-request mixin methods."""

from __future__ import annotations

import hashlib
import hmac
import json
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections import Counter, defaultdict
from datetime import datetime, timezone

from hc_data_platform.core.errors import ProblemException, problem

from ..access_models import (
    AccessAuditEventList,
    AccessDecisionCommand,
    AccessRequestStatus,
    AccountAccessOverview,
    AccountAccessRequest,
    AccountNotificationPage,
    AccountNotificationState,
    AccountNotificationUnreadCount,
    CapabilityRequest,
    CapabilityRequestCreate,
    CapabilityRequestList,
    MembershipRequest,
    MembershipRequestCreate,
    MembershipRequestList,
    OrganizationMembershipRequestCreate,
)
from ..access_repository import (
    can_approve_delivery,
    can_manage_project,
    check_grant_decision,
)
from ..auth import AuthContext
from ..capabilities import (
    expand_project_roles,
)


class _AccessServiceRequestsMixin:
    def notification_unread_count(self, *, auth: AuthContext) -> AccountNotificationUnreadCount:
        return AccountNotificationUnreadCount(
            unread_count=self._repository.count_unread_notifications(principal_id=auth.subject_id)
        )

    def create_personal_organization(self, auth, cmd, key, request_id):
        return self._repository.create_personal_organization(auth, cmd, key, request_id)

    def change_directory(self, auth, cmd, key, request_id):
        return self._repository.change_directory(auth, cmd, key, request_id)

    def assert_directory_active(self, org, project):
        self._repository.assert_directory_active(org, project)

    def archived_directory(self, auth):
        return self._repository.archived_directory(auth)

    def create_managed_project(self,auth,cmd,request_id):
        return self._repository.create_managed_project(auth,cmd,request_id)

    def governance_directory(self, auth):
        return self._repository.governance_directory(auth)

    def joinable_projects(self, auth, org, principal=None):
        return self._repository.joinable_projects(auth, org, principal)

    def assign_project_member(self, auth, org, project, principal, key, request_id):
        self._repository.assign_project_member(auth, org, project, principal, key, request_id)

    def governance_members(self, auth, organization, project, offset, *, unassigned_only=False):
        if project is not None and unassigned_only:
            raise problem(status=422, code="INVALID_ARGUMENT", title="Invalid member filter",
                          detail="Unassigned members can only be listed at organization scope.")
        return self._repository.governance_members(auth, organization, project, offset, unassigned_only=unassigned_only)

    def governance_inbox(self, auth, organization, project, offset):
        return self._repository.governance_inbox(auth, organization, project, offset)

    def managed_member_detail(self,auth,principal,org,project):
        return self._repository.managed_member_detail(auth,principal,org,project)

    def set_managed_roles(self,auth,principal,command,request_id):
        return self._repository.set_member_assignments(auth,principal,command,request_id)

    def set_managed_permissions(self, auth, principal, command, request_id):
        return self._repository.set_member_assignments(auth, principal, command, request_id)

    def remove_managed_member(self, auth, principal, command, request_id):
        self._repository.remove_managed_member(auth, principal, command, request_id)

    def change_administrator(self, auth, principal, cmd, request_id):
        return self._repository.change_administrator(auth, principal, cmd, request_id)

    def account_access_overview(self, *, auth: AuthContext) -> AccountAccessOverview:
        return self._repository.account_access_overview(principal_id=auth.subject_id)

    def create_organization_membership_request(
        self,
        *,
        auth: AuthContext,
        command: OrganizationMembershipRequestCreate,
        idempotency_key: str,
        request_id: str,
    ) -> AccountAccessRequest:
        self._abuse_protection.check_authenticated(
            operation="organization-membership.create", subject_hint=auth.subject_id
        )
        return self._repository.create_organization_membership_request(
            auth=auth,
            organization_id_or_join_code=command.organization_id_or_join_code,
            reason=command.reason,
            idempotency_key=idempotency_key,
            request_id=request_id,
        )

    def decide_organization_membership_request(
        self,
        *,
        auth: AuthContext,
        access_request_id: str,
        target_status: AccessRequestStatus,
        command: AccessDecisionCommand,
        idempotency_key: str,
        request_id: str,
    ) -> AccountAccessRequest:
        return self._repository.decide_organization_membership_request(
            auth=auth,
            access_request_id=access_request_id,
            target_status=target_status,
            reason=command.reason,
            idempotency_key=idempotency_key,
            request_id=request_id,
        )

    def withdraw_organization_membership_request(
        self,
        *,
        auth: AuthContext,
        access_request_id: str,
        idempotency_key: str,
        request_id: str,
    ) -> AccountAccessRequest:
        return self._repository.withdraw_organization_membership_request(
            auth=auth,
            access_request_id=access_request_id,
            idempotency_key=idempotency_key,
            request_id=request_id,
        )

    def notifications(
        self,
        *,
        auth: AuthContext,
        state: AccountNotificationState | None,
        cursor: str | None,
        limit: int,
    ) -> AccountNotificationPage:
        if limit not in {20, 50}:
            raise problem(
                status=422,
                code="NOTIFICATION_PAGE_LIMIT_INVALID",
                title="Invalid notification page size",
                detail="Notification page size must be 20 or 50.",
            )
        before = self._decode_notification_cursor(cursor, auth.subject_id, state)
        rows = self._repository.list_notifications(
            principal_id=auth.subject_id,
            state=state,
            before=before,
            limit=limit + 1,
        )
        items = rows[:limit]
        next_cursor = (
            self._encode_notification_cursor(
                items[-1].created_at, items[-1].notification_id, auth.subject_id, state
            )
            if len(rows) > limit and items
            else None
        )
        return AccountNotificationPage(items=items, next_cursor=next_cursor)

    def mark_notification_read(
        self, *, auth: AuthContext, notification_id: str, request_id: str
    ) -> None:
        self._repository.mark_notification_read(
            principal_id=auth.subject_id,
            notification_id=notification_id,
            request_id=request_id,
        )

    @staticmethod
    def _encode_notification_cursor(
        created_at: datetime,
        notification_id: str,
        subject_id: str,
        state: AccountNotificationState | None,
    ) -> str:
        payload = json.dumps(
            {
                "created_at": created_at.astimezone(timezone.utc).isoformat(),
                "notification_id": notification_id,
                "subject_id": subject_id,
                "state": None if state is None else state.value,
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return urlsafe_b64encode(payload).decode("ascii").rstrip("=")

    @staticmethod
    def _decode_notification_cursor(
        value: str | None,
        subject_id: str,
        state: AccountNotificationState | None,
    ) -> tuple[datetime, str] | None:
        if value is None:
            return None
        try:
            decoded = value + "=" * (-len(value) % 4)
            raw = json.loads(urlsafe_b64decode(decoded.encode("ascii")))
            if (
                not isinstance(raw, dict)
                or raw.get("subject_id") != subject_id
                or raw.get("state") != (None if state is None else state.value)
                or not isinstance(raw.get("notification_id"), str)
                or not raw["notification_id"]
                or not isinstance(raw.get("created_at"), str)
            ):
                raise ValueError
            created_at = datetime.fromisoformat(raw["created_at"].replace("Z", "+00:00"))
            if created_at.tzinfo is None:
                raise ValueError
            return created_at.astimezone(timezone.utc), raw["notification_id"]
        except (TypeError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
            raise problem(
                status=400,
                code="INVALID_NOTIFICATION_CURSOR",
                title="Invalid notification cursor",
                detail="Refresh the notification list before loading more items.",
            ) from exc

    @staticmethod
    def _session_fingerprint(token: str, payload: dict[str, object]) -> str:
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hmac.new(token.encode("utf-8"), encoded, hashlib.sha256).hexdigest()

    def create_membership_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        command: MembershipRequestCreate,
        idempotency_key: str,
        request_id: str,
    ) -> MembershipRequest:
        self._abuse_protection.check_authenticated(
            operation="membership.create", subject_hint=auth.subject_id
        )
        return self._repository.create_membership_request(
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            reason=command.reason,
            idempotency_key=idempotency_key,
            request_id=request_id,
        )

    def list_membership_requests(
        self, *, auth: AuthContext, organization_id: str, project_id: str
    ) -> MembershipRequestList:
        return MembershipRequestList(
            items=self._repository.list_membership_requests(
                auth=auth, organization_id=organization_id, project_id=project_id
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
        return self._repository.get_membership_request(
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            access_request_id=access_request_id,
        )

    def decide_membership_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
        target_status: AccessRequestStatus,
        command: AccessDecisionCommand,
        idempotency_key: str,
        request_id: str,
    ) -> MembershipRequest:
        self._abuse_protection.check_authenticated(
            operation=f"membership.{target_status.value.lower()}",
            subject_hint=auth.subject_id,
        )
        return self._repository.decide_membership_request(
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            access_request_id=access_request_id,
            target_status=target_status,
            reason=command.reason,
            idempotency_key=idempotency_key,
            request_id=request_id,
        )

    def withdraw_membership_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
        command: AccessDecisionCommand,
        idempotency_key: str,
        request_id: str,
    ) -> MembershipRequest:
        self._abuse_protection.check_authenticated(
            operation="membership.withdraw", subject_hint=auth.subject_id
        )
        return self._repository.withdraw_membership_request(
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            access_request_id=access_request_id,
            reason=command.reason,
            idempotency_key=idempotency_key,
            request_id=request_id,
        )

    def create_capability_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        command: CapabilityRequestCreate,
        idempotency_key: str,
        request_id: str,
    ) -> CapabilityRequest:
        self._abuse_protection.check_authenticated(
            operation="capability.create", subject_hint=auth.subject_id
        )
        # Effective capabilities are always intersected with active membership by
        # resolve_session. Whether membership is also a submission prerequisite remains an
        # OPEN-03 policy decision and is therefore injected rather than hard-coded.
        self._capability_request_admission.check(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        return self._repository.create_capability_request(
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            capability_keys=command.capability_keys,
            expires_at=command.expires_at,
            resource_id=command.resource_id,
            replaces_request_id=command.replaces_request_id,
            reason=command.reason,
            idempotency_key=idempotency_key,
            request_id=request_id,
        )

    def list_capability_requests(
        self, *, auth: AuthContext, organization_id: str, project_id: str
    ) -> CapabilityRequestList:
        items = self._repository.list_capability_requests(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        now = datetime.now(timezone.utc)
        active = {}
        counts = defaultdict(Counter)
        for item in items:
            if item.status is AccessRequestStatus.APPROVED and (not item.expires_at or item.expires_at > now):
                grants = expand_project_roles(item.effective_grant_keys)
                active[(item.requester_id, item.request_id)] = grants
                counts[item.requester_id].update(grants)

        manager = can_manage_project(auth, project_id, organization_id) or can_approve_delivery(auth, project_id, organization_id)
        result = []
        for item in items:
            if item.status is AccessRequestStatus.PENDING:
                before = counts[item.requester_id]
                proposed = expand_project_roles(item.effective_grant_keys)
                previous = active.get((item.requester_id, item.replaces_request_id), ())
                item = item.model_copy(update={
                    "project_grants_added": tuple(sorted(proposed - before.keys())),
                    "project_grants_removed": tuple(sorted(key for key in previous
                        if before[key] == 1 and key not in proposed)),
                })
            if manager:
                transitions = {
                    AccessRequestStatus.PENDING: (("approve", AccessRequestStatus.APPROVED),
                                                  ("reject", AccessRequestStatus.REJECTED)),
                    AccessRequestStatus.APPROVED: (("revoke", AccessRequestStatus.REVOKED),),
                }
                decisions = []
                for name, target in transitions.get(item.status, ()):
                    try:
                        check_grant_decision(auth, item, target)
                    except ProblemException:
                        continue
                    decisions.append(name)
                item = item.model_copy(update={"allowed_decisions": tuple(decisions)})
            result.append(item)
        return CapabilityRequestList(items=tuple(result))

    def get_capability_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
    ) -> CapabilityRequest:
        return self._repository.get_capability_request(
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            access_request_id=access_request_id,
        )

    def decide_capability_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
        target_status: AccessRequestStatus,
        command: AccessDecisionCommand,
        idempotency_key: str,
        request_id: str,
    ) -> CapabilityRequest:
        self._abuse_protection.check_authenticated(
            operation=f"capability.{target_status.value.lower()}",
            subject_hint=auth.subject_id,
        )
        return self._repository.decide_capability_request(
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            access_request_id=access_request_id,
            target_status=target_status,
            reason=command.reason,
            idempotency_key=idempotency_key,
            request_id=request_id,
        )

    def withdraw_capability_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
        command: AccessDecisionCommand,
        idempotency_key: str,
        request_id: str,
    ) -> CapabilityRequest:
        self._abuse_protection.check_authenticated(
            operation="capability.withdraw", subject_hint=auth.subject_id
        )
        return self._repository.withdraw_capability_request(
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            access_request_id=access_request_id,
            reason=command.reason,
            idempotency_key=idempotency_key,
            request_id=request_id,
        )

    def list_audit_events(
        self, *, auth: AuthContext, organization_id: str, project_id: str
    ) -> AccessAuditEventList:
        return AccessAuditEventList(
            items=self._repository.list_audit_events(
                auth=auth, organization_id=organization_id, project_id=project_id
            )
        )
