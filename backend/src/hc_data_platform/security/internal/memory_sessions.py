"""In-memory session lifecycle and notification mixin."""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from datetime import datetime
from uuid import uuid4

from ..access_models import (
    AccessRequestStatus,
    AccountCredential,
    AccountNotification,
    AccountNotificationState,
    AccountStatus,
    AvailableScope,
    OwnSession,
    ResolvedSession,
    SessionIssueCapacityRejected,
    SessionIssued,
    SessionIssueResult,
    SessionIssueStaleCredentials,
)
from ..access_repository import (
    _bounded_session_retry_after_seconds,
    _current_session_protected,
    _not_found,
    _now,
    _OpaqueSessionRecord,
    _session_invalid,
    _utc_timestamp,
)
from ..capabilities import (
    CAPABILITY_PLATFORM_ADMIN,
    ORGANIZATION_ADMIN_PROJECT_CAPABILITIES,
)


class _MemorySessionsMixin:
    def create_session(
        self,
        *,
        principal_id: str,
        token_hash: str,
        expected_password_hash: str,
        expected_credential_revision: int,
        request_id: str,
    ) -> SessionIssueResult:
        with self._lock:
            account = self._accounts.get(principal_id)
            if (
                account is None
                or account.principal.status is not AccountStatus.ACTIVE
                or account.credential_revision != expected_credential_revision
                or not secrets.compare_digest(account.password_hash, expected_password_hash)
            ):
                return SessionIssueStaleCredentials()
            timestamp = _utc_timestamp(self._clock)
            self._expire_sessions(
                principal_id=principal_id,
                timestamp=timestamp,
                request_id=request_id,
            )
            self._revoke_invalid_sessions(
                account=account,
                timestamp=timestamp,
                request_id=request_id,
            )
            active = tuple(
                session
                for session in self._sessions.values()
                if session.principal_id == principal_id
                and session.revoked_at is None
                and session.credential_revision == account.credential_revision
            )
            if len(active) >= self._max_active_sessions:
                earliest_expiry = min(
                    min(
                        session.last_seen_at + self._session_idle_ttl,
                        session.issued_at + self._session_absolute_ttl,
                    )
                    for session in active
                )
                retry_after_seconds = _bounded_session_retry_after_seconds(
                    expires_at=earliest_expiry,
                    timestamp=timestamp,
                )
                audit_checkpoint = len(self._audit)
                try:
                    self._append_audit(
                        scope_kind="PLATFORM",
                        project_id=None,
                        actor_id=principal_id,
                        action="auth.login.succeeded",
                        resource_type="account",
                        resource_id=principal_id,
                        request_id=request_id,
                        outcome="SUCCEEDED",
                        occurred_at=timestamp,
                    )
                    self._append_audit(
                        scope_kind="PLATFORM",
                        project_id=None,
                        actor_id=principal_id,
                        action="auth.session.admission.denied",
                        resource_type="account",
                        resource_id=principal_id,
                        request_id=request_id,
                        outcome="DENIED",
                        safe_details={"reason": "SESSION_LIMIT_REACHED"},
                        occurred_at=timestamp,
                    )
                except Exception:
                    del self._audit[audit_checkpoint:]
                    raise
                return SessionIssueCapacityRejected(retry_after_seconds=retry_after_seconds)

            if token_hash in self._sessions:
                raise RuntimeError("opaque session token hash collision")
            session_id = str(uuid4())
            session = _OpaqueSessionRecord(
                session_id=session_id,
                principal_id=principal_id,
                credential_revision=account.credential_revision,
                issued_at=timestamp,
                last_seen_at=timestamp,
            )
            audit_checkpoint = len(self._audit)
            try:
                self._append_audit(
                    scope_kind="PLATFORM",
                    project_id=None,
                    actor_id=principal_id,
                    action="auth.session.created",
                    resource_type="session",
                    resource_id=session_id,
                    request_id=request_id,
                    outcome="SUCCEEDED",
                    occurred_at=timestamp,
                )
                self._append_audit(
                    scope_kind="PLATFORM",
                    project_id=None,
                    actor_id=principal_id,
                    action="auth.login.succeeded",
                    resource_type="account",
                    resource_id=principal_id,
                    request_id=request_id,
                    outcome="SUCCEEDED",
                    occurred_at=timestamp,
                )
            except Exception:
                del self._audit[audit_checkpoint:]
                raise
            self._sessions[token_hash] = session
            return SessionIssued(session_id=session_id)

    def resolve_session(
        self,
        token_hash: str,
        *,
        request_id: str | None = None,
        allow_session_mutation: bool = True,
    ) -> ResolvedSession | None:
        with self._lock:
            session = self._sessions.get(token_hash)
            if session is None or session.revoked_at is not None:
                return None
            audit_request_id = request_id or str(uuid4())
            timestamp = _utc_timestamp(self._clock)
            if self._session_expired(session, timestamp):
                if allow_session_mutation:
                    self._expire_session(
                        session,
                        timestamp=timestamp,
                        request_id=audit_request_id,
                    )
                return None
            principal_id = session.principal_id
            account = self._accounts.get(principal_id)
            if account is None or account.principal.status is not AccountStatus.ACTIVE:
                if allow_session_mutation:
                    self._revoke_invalid_session(
                        session,
                        reason="ACCOUNT_DISABLED",
                        timestamp=timestamp,
                        request_id=audit_request_id,
                    )
                return None
            if session.credential_revision != account.credential_revision:
                if allow_session_mutation:
                    self._revoke_invalid_session(
                        session,
                        reason="PASSWORD_CHANGED",
                        timestamp=timestamp,
                        request_id=audit_request_id,
                    )
                return None
            if allow_session_mutation and timestamp >= (
                session.last_seen_at + self._session_touch_interval
            ):
                session.last_seen_at = timestamp
            platform_capabilities = self._platform_capabilities.get(principal_id, set())
            # Selectable projects come from platform, organization or direct project membership.
            projects = (
                sorted(self._organization_projects)
                if CAPABILITY_PLATFORM_ADMIN in platform_capabilities
                else sorted(
                    (organization_id, project_id)
                    for member_id, organization_id, project_id in self._memberships
                    if member_id == principal_id
                )
            )
            managed={o for a,o in self._organization_admins if a==principal_id}
            projects=sorted(set(projects)|{(o,p) for o,p in self._organization_projects if o in managed})
            scopes = tuple(
                AvailableScope(
                    organization_id=organization_id,
                    organization_name=self._organization_names.get(organization_id,organization_id),
                    project_id=project_id,
                    project_name=self._project_names.get((organization_id,project_id),project_id),
                    region_codes=(),
                    project_wide=True,
                    capabilities=tuple(
                        sorted(
                            set()
                            if CAPABILITY_PLATFORM_ADMIN in platform_capabilities
                            else {
                                capability
                                for request in self._capability_requests.values()
                                if request.requester_id == principal_id
                                and request.organization_id == organization_id
                                and request.project_id == project_id
                                and request.status is AccessRequestStatus.APPROVED
                                and (request.expires_at is None or request.expires_at > timestamp)
                                for capability in request.effective_grant_keys
                            } | self._direct_project_grants.get((principal_id,organization_id,project_id),set()) | (ORGANIZATION_ADMIN_PROJECT_CAPABILITIES if organization_id in managed else set())
                            | ({"role.project_admin"} if (principal_id,organization_id,project_id) in self._project_admins else set())
                        )
                    ),
                )
                for organization_id, project_id in projects
            )
            return ResolvedSession(
                session_id=session.session_id,
                principal=account.principal,
                capability_revision=account.capability_revision,
                scopes=scopes,
                organization_ids=frozenset(o for user,o in self._organization_memberships if user == principal_id),
                managed_organization_ids=frozenset(managed),
                platform_capabilities=tuple(sorted(platform_capabilities)),
            )

    def list_own_sessions(
        self, *, principal_id: str, current_session_id: str
    ) -> tuple[OwnSession, ...]:
        with self._lock:
            account = self._accounts.get(principal_id)
            if account is None or account.principal.status is not AccountStatus.ACTIVE:
                raise _session_invalid()
            now = _utc_timestamp(self._clock)
            items = [
                OwnSession(
                    session_id=s.session_id,
                    issued_at=s.issued_at,
                    last_seen_at=s.last_seen_at,
                    current=s.session_id == current_session_id,
                )
                for s in self._sessions.values()
                if s.principal_id == principal_id
                and s.revoked_at is None
                and s.credential_revision == account.credential_revision
                and not self._session_expired(s, now)
            ]
            if not any(item.current for item in items):
                raise _session_invalid()
            return tuple(
                sorted(items, key=lambda item: (item.issued_at, item.session_id), reverse=True)
            )

    def revoke_other_session(
        self, *, principal_id: str, current_token_hash: str, target_id: str, request_id: str
    ) -> None:
        with self._lock:
            account, current, timestamp = self._require_current_session(
                principal_id=principal_id,
                current_token_hash=current_token_hash,
                request_id=request_id,
            )
            if current.session_id == target_id:
                raise _current_session_protected()
            for session in self._sessions.values():
                if (
                    session.principal_id == principal_id
                    and session.session_id == target_id
                    and session.revoked_at is None
                    and session.credential_revision == account.credential_revision
                    and not self._session_expired(session, timestamp)
                ):
                    self._revoke_invalid_session(
                        session,
                        reason="LOGOUT",
                        audit_context={
                            "source": "OWNER_REVOKED",
                            "initiating_session_id": current.session_id,
                        },
                        timestamp=timestamp,
                        request_id=request_id,
                    )
                    return

    def revoke_session(self, *, token_hash: str, request_id: str) -> None:
        with self._lock:
            session = self._sessions.get(token_hash)
            if session is None:
                return
            if session.revoked_at is not None:
                return
            timestamp = _utc_timestamp(self._clock)
            session.revoked_at = timestamp
            session.revocation_reason = "LOGOUT"
            self._append_audit(
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=session.principal_id,
                action="auth.session.revoked",
                resource_type="session",
                resource_id=session.session_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                occurred_at=timestamp,
            )

    def _expire_sessions(
        self,
        *,
        principal_id: str,
        timestamp: datetime,
        request_id: str | None,
    ) -> None:
        for session in self._sessions.values():
            if (
                session.principal_id == principal_id
                and session.revoked_at is None
                and self._session_expired(session, timestamp)
            ):
                self._expire_session(session, timestamp=timestamp, request_id=request_id)

    def _require_current_session(
        self,
        *,
        principal_id: str,
        current_token_hash: str,
        request_id: str,
    ) -> tuple[AccountCredential, _OpaqueSessionRecord, datetime]:
        account = self._accounts.get(principal_id)
        session = self._sessions.get(current_token_hash)
        if (
            account is None
            or session is None
            or session.principal_id != principal_id
            or session.revoked_at is not None
        ):
            raise _session_invalid()
        timestamp = _utc_timestamp(self._clock)
        if self._session_expired(session, timestamp):
            self._expire_session(session, timestamp=timestamp, request_id=request_id)
            raise _session_invalid()
        if account.principal.status is not AccountStatus.ACTIVE:
            self._revoke_invalid_session(
                session,
                reason="ACCOUNT_DISABLED",
                timestamp=timestamp,
                request_id=request_id,
            )
            raise _session_invalid()
        if session.credential_revision != account.credential_revision:
            self._revoke_invalid_session(
                session,
                reason="PASSWORD_CHANGED",
                timestamp=timestamp,
                request_id=request_id,
            )
            raise _session_invalid()
        return account, session, timestamp

    def _expire_session(
        self,
        session: _OpaqueSessionRecord,
        *,
        timestamp: datetime,
        request_id: str | None,
    ) -> None:
        session.revoked_at = timestamp
        session.revocation_reason = "EXPIRED"
        self._append_audit(
            scope_kind="PLATFORM",
            project_id=None,
            actor_id=session.principal_id,
            action="auth.session.expired",
            resource_type="session",
            resource_id=session.session_id,
            request_id=request_id or str(uuid4()),
            outcome="SUCCEEDED",
            safe_details={"reason": "EXPIRED"},
            occurred_at=timestamp,
        )

    def _revoke_invalid_sessions(
        self,
        *,
        account: AccountCredential,
        timestamp: datetime,
        request_id: str,
    ) -> None:
        for session in self._sessions.values():
            if (
                session.principal_id == account.principal.principal_id
                and session.revoked_at is None
                and session.credential_revision != account.credential_revision
            ):
                self._revoke_invalid_session(
                    session,
                    reason="PASSWORD_CHANGED",
                    timestamp=timestamp,
                    request_id=request_id,
                )

    def _revoke_invalid_session(
        self,
        session: _OpaqueSessionRecord,
        *,
        reason: str,
        timestamp: datetime,
        request_id: str,
        audit_context: Mapping[str, str] | None = None,
    ) -> None:
        session.revoked_at = timestamp
        session.revocation_reason = reason
        self._append_audit(
            scope_kind="PLATFORM",
            project_id=None,
            actor_id=session.principal_id,
            action="auth.session.revoked",
            resource_type="session",
            resource_id=session.session_id,
            request_id=request_id,
            outcome="SUCCEEDED",
            safe_details={**(audit_context or {}), "reason": reason},
            occurred_at=timestamp,
        )

    def _session_expired(self, session: _OpaqueSessionRecord, timestamp: datetime) -> bool:
        return (
            timestamp >= session.last_seen_at + self._session_idle_ttl
            or timestamp >= session.issued_at + self._session_absolute_ttl
        )

    def record_failed_login(self, *, principal_id: str | None, request_id: str) -> None:
        with self._lock:
            self._append_audit(
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=principal_id,
                action="auth.login.failed",
                resource_type="account",
                resource_id=principal_id or "anonymous-subject",
                request_id=request_id,
                outcome="DENIED",
            )

    def count_unread_notifications(self, *, principal_id: str) -> int:
        with self._lock:
            return sum(
                notification.state is AccountNotificationState.UNREAD
                for notification in self._notifications.values()
                if self._notification_recipients.get(notification.notification_id) == principal_id
            )

    def list_notifications(
        self,
        *,
        principal_id: str,
        state: AccountNotificationState | None,
        before: tuple[datetime, str] | None,
        limit: int,
    ) -> tuple[AccountNotification, ...]:
        with self._lock:
            owned = tuple(
                notification
                for notification in self._notifications.values()
                if self._notification_recipients.get(notification.notification_id) == principal_id
                and (state is None or notification.state is state)
                and (
                    before is None
                    or (notification.created_at, notification.notification_id) < before
                )
            )
        return tuple(
            sorted(owned, key=lambda item: (item.created_at, item.notification_id), reverse=True)[
                :limit
            ]
        )

    def mark_notification_read(
        self, *, principal_id: str, notification_id: str, request_id: str
    ) -> bool:
        with self._lock:
            notification = self._notifications.get(notification_id)
            if (
                notification is None
                or self._notification_recipients.get(notification_id) != principal_id
            ):
                raise _not_found("notification")
            if notification.state is AccountNotificationState.READ:
                return False
            timestamp = _now()
            self._notifications[notification_id] = notification.model_copy(
                update={"state": AccountNotificationState.READ, "read_at": timestamp}
            )
            self._append_audit(
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=principal_id,
                action="account.notification.read",
                resource_type="account_notification",
                resource_id=notification_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"kind": notification.kind.value},
                occurred_at=timestamp,
            )
            return True
