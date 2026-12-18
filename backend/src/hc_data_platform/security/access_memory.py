"""In-memory scope-enforcing reference implementation of AccessRepository."""

from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping
from datetime import datetime
from threading import RLock
from uuid import uuid4

from hc_data_platform.core.errors import problem

from .access_models import (
    AccessAuditEvent,
    AccessRequestStatus,
    AccountAccessRequest,
    AccountCredential,
    AccountNotification,
    AccountNotificationKind,
    AccountNotificationResourceType,
    AccountNotificationState,
    AccountProfileRecord,
    CapabilityRequest,
    MembershipRequest,
)
from .access_repository import (
    DEFAULT_MAX_ACTIVE_SESSIONS,
    DEFAULT_SESSION_ABSOLUTE_TTL_SECONDS,
    DEFAULT_SESSION_IDLE_TTL_SECONDS,
    DEFAULT_SESSION_TOUCH_INTERVAL_SECONDS,
    _AccountSecurityChallengeRecord,
    _fingerprint,
    _now,
    _OpaqueSessionRecord,
    _session_lifecycle_durations,
)
from .internal.governance_memory import MemoryGovernance
from .internal.memory_accounts import _MemoryAccountsMixin
from .internal.memory_admin import _MemoryAdminMixin
from .internal.memory_requests import _MemoryRequestsMixin
from .internal.memory_sessions import _MemorySessionsMixin


class InMemoryAccessRepository(
    _MemoryAccountsMixin,
    _MemorySessionsMixin,
    _MemoryRequestsMixin,
    _MemoryAdminMixin,
    MemoryGovernance,
):
    """Thread-safe executable specification for the PostgreSQL adapter."""

    def __init__(
        self,
        *,
        session_idle_ttl_seconds: int = DEFAULT_SESSION_IDLE_TTL_SECONDS,
        session_absolute_ttl_seconds: int = DEFAULT_SESSION_ABSOLUTE_TTL_SECONDS,
        session_touch_interval_seconds: int = DEFAULT_SESSION_TOUCH_INTERVAL_SECONDS,
        max_active_sessions: int = DEFAULT_MAX_ACTIVE_SESSIONS,
        clock: Callable[[], datetime] = _now,
        organization_projects: tuple[tuple[str, str], ...] = (),
    ) -> None:
        (
            self._session_idle_ttl,
            self._session_absolute_ttl,
            self._session_touch_interval,
        ) = _session_lifecycle_durations(
            session_idle_ttl_seconds=session_idle_ttl_seconds,
            session_absolute_ttl_seconds=session_absolute_ttl_seconds,
            session_touch_interval_seconds=session_touch_interval_seconds,
            max_active_sessions=max_active_sessions,
        )
        self._max_active_sessions = max_active_sessions
        self._clock = clock
        self._accounts: dict[str, AccountCredential] = {}
        self._username_index: dict[str, str] = {}
        self._sessions: dict[str, _OpaqueSessionRecord] = {}
        self._account_security_challenges: dict[str, _AccountSecurityChallengeRecord] = {}
        self._platform_capabilities: dict[str, set[str]] = {}
        self._deleted_accounts: dict[str, datetime] = {}
        self._memberships: set[tuple[str, str, str]] = set()
        self._organization_memberships: set[tuple[str, str]] = set()
        self._organization_projects = set(organization_projects)
        self._organization_names = {o:o for o,_ in self._organization_projects}
        self._project_names = {k:k[1] for k in self._organization_projects}
        self._join_codes: dict[str,str|None] = {}
        self._retention_deadlines: dict[tuple[str,str], datetime] = {}
        self._disabled_id_applications: set[str] = set()
        self._retired: dict[tuple[str,str],tuple[str,str]] = {}
        self._organization_membership_requests: dict[str, AccountAccessRequest] = {}
        self._organization_admins: set[tuple[str,str]] = set()
        self._direct_project_grants: dict[tuple[str,str,str], set[str]] = {}
        self._project_admins: set[tuple[str,str,str]] = set()
        self._organization_request_owners: dict[str, str] = {}
        self._membership_requests: dict[str, MembershipRequest] = {}
        self._capability_requests: dict[str, CapabilityRequest] = {}
        self._notifications: dict[str, AccountNotification] = {}
        self._notification_recipients: dict[str, str] = {}
        self._notification_event_keys: set[tuple[str, str]] = set()
        self._idempotency: dict[tuple[str, str, str], tuple[str, str]] = {}
        self._account_idempotency: dict[
            tuple[str, str, str], tuple[str, AccountProfileRecord, int]
        ] = {}
        self._audit: list[AccessAuditEvent] = []
        self._lock = RLock()

    @staticmethod
    def _profile_record(account: AccountCredential) -> AccountProfileRecord:
        return AccountProfileRecord(
            principal_id=account.principal.principal_id,
            username=account.principal.username,
            display_name=account.principal.display_name,
            status=account.principal.status,
            created_at=account.principal.created_at,
            updated_at=account.updated_at,
            password_changed_at=account.password_changed_at,
            revision=account.account_revision,
        )

    def _repeat_account_command(
        self,
        principal_id: str,
        operation: str,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> tuple[AccountProfileRecord, int] | None:
        previous = self._account_idempotency.get((principal_id, operation, idempotency_key))
        if previous is None:
            return None
        previous_fingerprint, profile, count = previous
        if not secrets.compare_digest(previous_fingerprint, request_fingerprint):
            raise problem(
                status=409,
                code="IDEMPOTENCY_KEY_REUSED",
                title="Idempotency key reused",
                detail="The idempotency key was already used with a different request.",
            )
        return profile, count

    def _remember_account_command(
        self,
        principal_id: str,
        operation: str,
        idempotency_key: str,
        request_fingerprint: str,
        profile: AccountProfileRecord,
        other_sessions_revoked: int,
    ) -> None:
        self._account_idempotency[(principal_id, operation, idempotency_key)] = (
            request_fingerprint,
            profile,
            other_sessions_revoked,
        )

    def _repeat(
        self,
        actor_id: str,
        operation: str,
        idempotency_key: str,
        payload: Mapping[str, object],
    ) -> str | None:
        key = (actor_id, operation, idempotency_key)
        previous = self._idempotency.get(key)
        if previous is None:
            return None
        fingerprint, resource_id = previous
        if fingerprint != _fingerprint(payload):
            raise problem(
                status=409,
                code="IDEMPOTENCY_KEY_REUSED",
                title="Idempotency key reused",
                detail="The idempotency key was already used with a different request.",
            )
        return resource_id

    def _remember(
        self,
        actor_id: str,
        operation: str,
        idempotency_key: str,
        payload: Mapping[str, object],
        resource_id: str,
    ) -> None:
        self._idempotency[(actor_id, operation, idempotency_key)] = (
            _fingerprint(payload),
            resource_id,
        )

    def _bump_revision(self, principal_id: str) -> None:
        account = self._accounts.get(principal_id)
        if account is None:
            return
        self._accounts[principal_id] = AccountCredential(
            principal=account.principal,
            canonical_username=account.canonical_username,
            password_hash=account.password_hash,
            capability_revision=account.capability_revision + 1,
            account_revision=account.account_revision,
            credential_revision=account.credential_revision,
            updated_at=account.updated_at,
            password_changed_at=account.password_changed_at,
            recovery_email=account.recovery_email,
        )

    def _consume_active_security_challenges(
        self,
        *,
        principal_id: str,
        purpose: str,
        timestamp: datetime,
    ) -> None:
        for challenge in self._account_security_challenges.values():
            if (
                challenge.principal_id == principal_id
                and challenge.purpose == purpose
                and challenge.consumed_at is None
            ):
                challenge.consumed_at = timestamp

    def _revoke_capability_requests(
        self,
        principal_id: str,
        organization_id: str,
        project_id: str,
        actor_id: str,
    ) -> None:
        timestamp = _now()
        for request_id, item in tuple(self._capability_requests.items()):
            if (
                item.requester_id == principal_id
                and item.organization_id == organization_id
                and item.project_id == project_id
                and item.status is AccessRequestStatus.APPROVED
            ):
                self._capability_requests[request_id] = item.model_copy(
                    update={
                        "status": AccessRequestStatus.REVOKED,
                        "decided_by": actor_id,
                        "updated_at": timestamp,
                        "revision": item.revision + 1,
                    }
                )

    def _audit_request(
        self, item: MembershipRequest, actor_id: str, action: str, request_id: str
    ) -> None:
        self._append_audit(
            scope_kind="PROJECT",
            organization_id=item.organization_id,
            project_id=item.project_id,
            actor_id=actor_id,
            action=action,
            resource_type="membership_request",
            resource_id=item.request_id,
            request_id=request_id,
            outcome="SUCCEEDED",
            safe_details={"status": item.status.value, "requester_id": item.requester_id},
        )

    def _create_notification(
        self,
        *,
        recipient_id: str,
        organization_id: str,
        project_id: str,
        resource_type: AccountNotificationResourceType,
        resource_id: str,
        event_key: str,
        kind: AccountNotificationKind,
    ) -> None:
        # Decisions are serialized by the same request lock; this id is only
        # created after a real transition, so idempotent repeats cannot emit a
        # second recipient event.
        if (recipient_id, event_key) in self._notification_event_keys:
            return
        notification_id = str(uuid4())
        created = _now()
        self._notifications[notification_id] = AccountNotification(
            notification_id=notification_id,
            kind=kind,
            organization_id=organization_id,
            project_id=project_id,
            resource_type=resource_type,
            resource_id=resource_id,
            state=AccountNotificationState.UNREAD,
            created_at=created,
        )
        self._notification_recipients[notification_id] = recipient_id
        self._notification_event_keys.add((recipient_id, event_key))

    def _audit_capability(
        self, item: CapabilityRequest, actor_id: str, action: str, request_id: str
    ) -> None:
        self._append_audit(
            scope_kind="PROJECT",
            organization_id=item.organization_id,
            project_id=item.project_id,
            actor_id=actor_id,
            action=action,
            resource_type="capability_request",
            resource_id=item.request_id,
            request_id=request_id,
            outcome="SUCCEEDED",
            safe_details={
                "status": item.status.value,
                "requester_id": item.requester_id,
                "capability_keys": list(item.capability_keys),
            },
        )

    def _append_audit(
        self,
        *,
        scope_kind: str,
        organization_id: str | None = None,
        project_id: str | None,
        actor_id: str | None,
        action: str,
        resource_type: str,
        resource_id: str,
        request_id: str,
        outcome: str,
        safe_details: dict[str, object] | None = None,
        occurred_at: datetime | None = None,
    ) -> None:
        self._audit.append(
            AccessAuditEvent(
                event_id=str(uuid4()),
                scope_kind=scope_kind,
                organization_id=organization_id,
                project_id=project_id,
                actor_id=actor_id,
                action=action,
                resource_type=resource_type,
                resource_id=resource_id,
                request_id=request_id,
                outcome=outcome,
                safe_details=safe_details or {},
                occurred_at=occurred_at or _now(),
            )
        )
