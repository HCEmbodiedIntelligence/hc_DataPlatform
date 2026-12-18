"""Repository contract and scope-enforcing in-memory reference implementation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import ceil
from typing import Protocol

from hc_data_platform.core.errors import ProblemException, problem

from .access_models import (
    AccessAuditEvent,
    AccessRequestStatus,
    AccountAccessOverview,
    AccountAccessRequest,
    AccountCredential,
    AccountNotification,
    AccountNotificationState,
    AccountOrganizationMembership,
    AccountPrincipal,
    AccountProfileRecord,
    CapabilityRequest,
    MembershipRequest,
    OwnSession,
    ResolvedSession,
    SessionIssueResult,
)
from .admin_accounts import (
    AdminAccountRepository,
)
from .auth import AuthContext
from .capabilities import KNOWN_BUSINESS_CAPABILITIES, PROJECT_ROLES
from .recovery import (
    AccountRecoveryRepository,
)
from .scope import ScopeGuard


def _now() -> datetime:
    return datetime.now(timezone.utc)


DEFAULT_SESSION_IDLE_TTL_SECONDS = 1_800
DEFAULT_SESSION_ABSOLUTE_TTL_SECONDS = 86_400
DEFAULT_SESSION_TOUCH_INTERVAL_SECONDS = 60
DEFAULT_MAX_ACTIVE_SESSIONS = 5
MAX_SESSION_RETRY_AFTER_SECONDS = 86_400


def _session_lifecycle_durations(
    *,
    session_idle_ttl_seconds: int,
    session_absolute_ttl_seconds: int,
    session_touch_interval_seconds: int,
    max_active_sessions: int,
) -> tuple[timedelta, timedelta, timedelta]:
    if session_touch_interval_seconds < 1:
        raise ValueError("session_touch_interval_seconds must be positive")
    if session_idle_ttl_seconds <= session_touch_interval_seconds:
        raise ValueError("session_idle_ttl_seconds must be greater than the touch interval")
    if session_absolute_ttl_seconds < session_idle_ttl_seconds:
        raise ValueError("session_absolute_ttl_seconds must be at least the idle TTL")
    if max_active_sessions < 1:
        raise ValueError("max_active_sessions must be positive")
    return (
        timedelta(seconds=session_idle_ttl_seconds),
        timedelta(seconds=session_absolute_ttl_seconds),
        timedelta(seconds=session_touch_interval_seconds),
    )


def _utc_timestamp(clock: Callable[[], datetime]) -> datetime:
    timestamp = clock()
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("session lifecycle clock must return a timezone-aware timestamp")
    return timestamp.astimezone(timezone.utc)


def _bounded_session_retry_after_seconds(*, expires_at: datetime, timestamp: datetime) -> int:
    seconds = ceil((expires_at - timestamp).total_seconds())
    return min(max(seconds, 1), MAX_SESSION_RETRY_AFTER_SECONDS)


@dataclass(slots=True)
class _OpaqueSessionRecord:
    session_id: str
    principal_id: str
    credential_revision: int
    issued_at: datetime
    last_seen_at: datetime
    revoked_at: datetime | None = None
    revocation_reason: str | None = None


@dataclass(slots=True)
class _AccountSecurityChallengeRecord:
    principal_id: str
    purpose: str
    target_email: str
    credential_revision: int
    token_hash: str
    created_at: datetime
    expires_at: datetime
    consumed_at: datetime | None = None


def _fingerprint(payload: Mapping[str, object]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _not_found(resource: str) -> ProblemException:
    return problem(
        status=404,
        code=f"{resource.upper()}_NOT_FOUND",
        title=f"{resource.replace('_', ' ').title()} not found",
        detail="The requested access object does not exist in this visible scope.",
    )


def _transition_conflict(status: AccessRequestStatus) -> ProblemException:
    return problem(
        status=409,
        code="ACCESS_REQUEST_STATE_CONFLICT",
        title="Access request state conflict",
        detail=f"The requested transition is not valid from {status.value}.",
        details={"current_status": status.value},
    )


def _organization_membership_required() -> ProblemException:
    return problem(status=403, code="ORGANIZATION_MEMBERSHIP_REQUIRED",
                   title="Organization membership required",
                   detail="请先加入该项目所属的组织，再申请或批准项目成员资格。")


def _account_principal_required() -> ProblemException:
    return problem(
        status=403,
        code="ACCOUNT_PRINCIPAL_REQUIRED",
        title="Platform account required",
        detail="Access requests can only be created by a registered platform account.",
    )


def _current_session_protected() -> ProblemException:
    return problem(
        status=409,
        code="CURRENT_SESSION_PROTECTED",
        title="Current session protected",
        detail="Use logout to close the current session.",
    )


def _session_invalid() -> ProblemException:
    return problem(
        status=401,
        code="SESSION_INVALID",
        title="Session invalid",
        detail="The session is revoked or no longer valid.",
    )


def _account_revision_conflict(current_revision: int) -> ProblemException:
    return problem(
        status=412,
        code="ETAG_MISMATCH",
        title="Account version changed",
        detail="The account changed after it was read.",
        details={"current_etag": f'"v{current_revision}"'},
    )


def _last_platform_admin_conflict() -> ProblemException:
    return problem(
        status=409,
        code="LAST_PLATFORM_ADMIN_REQUIRED",
        title="Last platform administrator required",
        detail="Promote another active platform administrator before changing this account.",
    )


def can_manage_project(
    auth: AuthContext, project_id: str, organization_id: str | None = None
) -> bool:
    """Management is capability based and never grants an implicit tenant bypass."""

    try:
        ScopeGuard.require(auth, project_id, organization_id=organization_id)
    except ProblemException:
        return False
    return auth.has_capability("access.manage", project_id, organization_id)


DELIVERY_GRANTS = frozenset({"export.read", "export.create", "export.download", "dataset_version.download_raw",
                             "dataset_version.download_manifest"})


def can_approve_delivery(auth: AuthContext, project_id: str, organization_id: str) -> bool:
    try:
        ScopeGuard.require(auth, project_id, organization_id=organization_id)
    except ProblemException:
        return False
    return auth.has_capability("access.download_approval.manage", project_id, organization_id)


def require_project_manager(
    auth: AuthContext, project_id: str, organization_id: str | None = None
) -> None:
    ScopeGuard.require(auth, project_id, organization_id=organization_id)
    if not auth.has_capability("access.manage", project_id, organization_id):
        raise problem(
            status=403,
            code="ACCESS_MANAGEMENT_REQUIRED",
            title="Access management permission required",
            detail="This project scope does not grant access-request management.",
        )


def require_independent_approval(auth: AuthContext, requester_id: str, status: AccessRequestStatus, *, project_organization: str | None = None) -> None:
    if project_organization and not auth.service_identity and (
        auth.is_platform_admin or project_organization in auth.managed_organization_ids
    ):
        return
    if status is AccessRequestStatus.APPROVED and auth.subject_id == requester_id:
        raise problem(status=403, code="SELF_APPROVAL_DENIED", title="Self approval denied",
                      detail="Another authorized person must approve the request.")


def check_grant_decision(auth: AuthContext, item: CapabilityRequest, status: AccessRequestStatus) -> None:
    require_independent_approval(auth, item.requester_id, status, project_organization=item.organization_id)
    if status is AccessRequestStatus.APPROVED and item.expires_at and item.expires_at <= _now():
        raise problem(status=409, code="GRANT_EXPIRED", title="Grant expired",
                      detail="The requested grant has already expired.")
    if auth.is_platform_admin:
        return
    keys = set(item.capability_keys)
    if keys <= DELIVERY_GRANTS and can_approve_delivery(auth, item.project_id, item.organization_id):
        return
    require_project_manager(auth, item.project_id, item.organization_id)
    if status is AccessRequestStatus.REJECTED:
        return
    if (not auth.service_identity and item.organization_id in auth.managed_organization_ids
            and keys <= (KNOWN_BUSINESS_CAPABILITIES | PROJECT_ROLES.keys())):
        return
    if keys == {"role.project_admin"} and auth.has_capability("organization.admin", item.project_id, item.organization_id):
        return
    ordinary_roles = PROJECT_ROLES.keys() - {"role.project_admin"}
    from .capabilities import ORDINARY_ROLE_PERMISSIONS
    ordinary = ordinary_roles | ORDINARY_ROLE_PERMISSIONS
    if keys <= ordinary:
        return
    raise problem(status=403, code="GRANT_AUTHORITY_REQUIRED", title="Grant authority required",
                  detail="The requested grant exceeds your delegation authority.")


def validate_transfer(auth: AuthContext, item: CapabilityRequest, previous: CapabilityRequest | None) -> None:
    if (previous is None or previous.requester_id != item.requester_id
        or previous.organization_id != item.organization_id or previous.project_id != item.project_id
        or previous.status is not AccessRequestStatus.APPROVED
        or not set(previous.capability_keys) <= PROJECT_ROLES.keys()):
        raise problem(status=409, code="ROLE_TRANSFER_CONFLICT", title="Role transfer conflict",
                      detail="The source role is no longer eligible for this transfer.")
    check_grant_decision(auth, previous, AccessRequestStatus.REVOKED)


class AccessRepository(AccountRecoveryRepository, AdminAccountRepository, Protocol):
    def register_account(
        self,
        *,
        canonical_username: str,
        display_username: str,
        password_hash: str,
        request_id: str,
    ) -> AccountPrincipal: ...

    def credential_for_username(self, canonical_username: str) -> AccountCredential | None: ...

    def credential_for_principal(self, principal_id: str) -> AccountCredential | None: ...

    def upgrade_password_hash(
        self,
        *,
        principal_id: str,
        expected_password_hash: str,
        upgraded_password_hash: str,
        request_id: str,
    ) -> bool: ...

    def get_account_profile(self, principal_id: str) -> AccountProfileRecord: ...

    def replay_account_command(
        self,
        *,
        principal_id: str,
        current_token_hash: str,
        operation: str,
        idempotency_key: str,
        request_fingerprint: str,
        request_id: str,
    ) -> tuple[AccountProfileRecord, int] | None: ...

    def update_account_profile(
        self,
        *,
        principal_id: str,
        current_token_hash: str,
        display_name: str,
        expected_revision: int,
        idempotency_key: str,
        request_fingerprint: str,
        request_id: str,
    ) -> AccountProfileRecord: ...

    def change_password(
        self,
        *,
        principal_id: str,
        current_token_hash: str,
        expected_password_hash: str,
        new_password_hash: str,
        expected_revision: int,
        idempotency_key: str,
        request_fingerprint: str,
        request_id: str,
    ) -> tuple[AccountProfileRecord, int]: ...

    def create_session(
        self,
        *,
        principal_id: str,
        token_hash: str,
        expected_password_hash: str,
        expected_credential_revision: int,
        request_id: str,
    ) -> SessionIssueResult: ...

    def resolve_session(
        self,
        token_hash: str,
        *,
        request_id: str | None = None,
        allow_session_mutation: bool = True,
    ) -> ResolvedSession | None: ...

    def list_own_sessions(
        self, *, principal_id: str, current_session_id: str
    ) -> tuple[OwnSession, ...]: ...

    def revoke_other_session(
        self, *, principal_id: str, current_token_hash: str, target_id: str, request_id: str
    ) -> None: ...

    def revoke_session(self, *, token_hash: str, request_id: str) -> None: ...

    def record_failed_login(self, *, principal_id: str | None, request_id: str) -> None: ...

    def count_unread_notifications(self, *, principal_id: str) -> int: ...

    def list_notifications(
        self,
        *,
        principal_id: str,
        state: AccountNotificationState | None,
        before: tuple[datetime, str] | None,
        limit: int,
    ) -> tuple[AccountNotification, ...]: ...

    def mark_notification_read(
        self, *, principal_id: str, notification_id: str, request_id: str
    ) -> bool: ...

    def list_organization_memberships(
        self, *, principal_id: str
    ) -> tuple[AccountOrganizationMembership, ...]: ...

    def create_personal_organization(self, auth, cmd, key, request_id): ...
    def change_directory(self, auth, cmd, key, request_id): ...
    def assert_directory_active(self, org, project): ...
    def archived_directory(self, auth): ...
    def create_managed_project(self,auth,cmd,request_id): ...

    def governance_directory(self, auth): ...
    def governance_members(self, auth, organization, project, offset): ...
    def governance_inbox(self, auth, organization, project, offset): ...
    def managed_member_detail(self, auth, principal, org, project): ...

    def set_member_assignments(self, auth, principal, command, request_id): ...

    def remove_managed_member(self, auth, principal, command, request_id) -> None: ...

    def change_administrator(self, auth, principal, cmd, request_id): ...

    def account_access_overview(self, *, principal_id: str) -> AccountAccessOverview: ...

    def create_organization_membership_request(
        self,
        *,
        auth: AuthContext,
        organization_id_or_join_code: str,
        reason: str,
        idempotency_key: str,
        request_id: str,
    ) -> AccountAccessRequest: ...

    def decide_organization_membership_request(
        self,
        *,
        auth: AuthContext,
        access_request_id: str,
        target_status: AccessRequestStatus,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> AccountAccessRequest: ...

    def withdraw_organization_membership_request(
        self,
        *,
        auth: AuthContext,
        access_request_id: str,
        idempotency_key: str,
        request_id: str,
    ) -> AccountAccessRequest: ...

    def create_membership_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        reason: str | None,
        idempotency_key: str,
        request_id: str,
    ) -> MembershipRequest: ...

    def list_membership_requests(
        self, *, auth: AuthContext, organization_id: str, project_id: str
    ) -> tuple[MembershipRequest, ...]: ...

    def get_membership_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
    ) -> MembershipRequest: ...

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
    ) -> MembershipRequest: ...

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
    ) -> MembershipRequest: ...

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
    ) -> CapabilityRequest: ...

    def list_capability_requests(
        self, *, auth: AuthContext, organization_id: str, project_id: str
    ) -> tuple[CapabilityRequest, ...]: ...

    def get_capability_request(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        access_request_id: str,
    ) -> CapabilityRequest: ...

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
    ) -> CapabilityRequest: ...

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
    ) -> CapabilityRequest: ...

    def list_audit_events(
        self, *, auth: AuthContext, organization_id: str, project_id: str
    ) -> tuple[AccessAuditEvent, ...]: ...


from .access_memory import InMemoryAccessRepository as InMemoryAccessRepository
