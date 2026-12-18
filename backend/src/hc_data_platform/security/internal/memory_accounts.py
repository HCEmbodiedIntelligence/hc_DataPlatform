"""In-memory account registration, profile, password, and recovery mixin."""

from __future__ import annotations

import secrets
from datetime import datetime
from uuid import uuid4

from hc_data_platform.core.errors import problem

from ..access_models import (
    AccountCredential,
    AccountPrincipal,
    AccountProfileRecord,
    AccountStatus,
)
from ..access_repository import (
    _account_revision_conflict,
    _AccountSecurityChallengeRecord,
    _not_found,
    _now,
    _session_invalid,
    _utc_timestamp,
)
from ..capabilities import (
    PLATFORM_ADMIN_CAPABILITIES,
)
from ..recovery import PasswordRecoveryCredential, PasswordRecoveryTarget


class _MemoryAccountsMixin:
    def register_account(
        self,
        *,
        canonical_username: str,
        display_username: str,
        password_hash: str,
        request_id: str,
    ) -> AccountPrincipal:
        with self._lock:
            if canonical_username in self._username_index:
                raise problem(
                    status=409,
                    code="ACCOUNT_REGISTRATION_CONFLICT",
                    title="Account registration conflict",
                    detail="The account could not be registered with these credentials.",
                )
            timestamp = _now()
            first_account = not self._accounts
            principal = AccountPrincipal(
                principal_id=str(uuid4()),
                username=display_username,
                display_name=display_username,
                status=AccountStatus.ACTIVE,
                created_at=timestamp,
            )
            self._accounts[principal.principal_id] = AccountCredential(
                principal=principal,
                canonical_username=canonical_username,
                password_hash=password_hash,
                capability_revision=int(first_account),
                account_revision=1,
                credential_revision=1,
                updated_at=timestamp,
                password_changed_at=timestamp,
                recovery_email=None,
            )
            self._username_index[canonical_username] = principal.principal_id
            if first_account:
                self._platform_capabilities[principal.principal_id] = set(
                    PLATFORM_ADMIN_CAPABILITIES
                )
            self._append_audit(
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=principal.principal_id,
                action="auth.registration.created",
                resource_type="account",
                resource_id=principal.principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={
                    "empty_account": not first_account,
                    "bootstrap_admin": first_account,
                },
                occurred_at=timestamp,
            )
            return principal

    def credential_for_username(self, canonical_username: str) -> AccountCredential | None:
        with self._lock:
            principal_id = self._username_index.get(canonical_username)
            return None if principal_id is None else self._accounts[principal_id]

    def credential_for_principal(self, principal_id: str) -> AccountCredential | None:
        with self._lock:
            return self._accounts.get(principal_id)

    def upgrade_password_hash(
        self,
        *,
        principal_id: str,
        expected_password_hash: str,
        upgraded_password_hash: str,
        request_id: str,
    ) -> bool:
        with self._lock:
            account = self._accounts.get(principal_id)
            if account is None or not secrets.compare_digest(
                account.password_hash, expected_password_hash
            ):
                return False
            self._accounts[principal_id] = AccountCredential(
                principal=account.principal,
                canonical_username=account.canonical_username,
                password_hash=upgraded_password_hash,
                capability_revision=account.capability_revision,
                account_revision=account.account_revision,
                credential_revision=account.credential_revision,
                updated_at=_now(),
                password_changed_at=account.password_changed_at,
                recovery_email=account.recovery_email,
            )
            self._append_audit(
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=principal_id,
                action="auth.password.rehashed",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"algorithm": "scrypt"},
            )
            return True

    def get_account_profile(self, principal_id: str) -> AccountProfileRecord:
        with self._lock:
            account = self._accounts.get(principal_id)
            if account is None:
                raise _not_found("account")
            return self._profile_record(account)

    def replay_account_command(
        self,
        *,
        principal_id: str,
        current_token_hash: str,
        operation: str,
        idempotency_key: str,
        request_fingerprint: str,
        request_id: str,
    ) -> tuple[AccountProfileRecord, int] | None:
        with self._lock:
            self._require_current_session(
                principal_id=principal_id,
                current_token_hash=current_token_hash,
                request_id=request_id,
            )
            return self._repeat_account_command(
                principal_id,
                operation,
                idempotency_key,
                request_fingerprint,
            )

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
    ) -> AccountProfileRecord:
        operation = "account.profile.update"
        with self._lock:
            account, _, timestamp = self._require_current_session(
                principal_id=principal_id,
                current_token_hash=current_token_hash,
                request_id=request_id,
            )
            replay = self._repeat_account_command(
                principal_id, operation, idempotency_key, request_fingerprint
            )
            if replay is not None:
                return replay[0]
            if account.account_revision != expected_revision:
                raise _account_revision_conflict(account.account_revision)
            principal = account.principal.model_copy(update={"display_name": display_name})
            updated = AccountCredential(
                principal=principal,
                canonical_username=account.canonical_username,
                password_hash=account.password_hash,
                capability_revision=account.capability_revision,
                account_revision=account.account_revision + 1,
                credential_revision=account.credential_revision,
                updated_at=timestamp,
                password_changed_at=account.password_changed_at,
                recovery_email=account.recovery_email,
            )
            self._accounts[principal_id] = updated
            profile = self._profile_record(updated)
            self._remember_account_command(
                principal_id,
                operation,
                idempotency_key,
                request_fingerprint,
                profile,
                0,
            )
            self._append_audit(
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=principal_id,
                action="account.profile.updated",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"changed_fields": ["display_name"]},
                occurred_at=timestamp,
            )
            return profile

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
    ) -> tuple[AccountProfileRecord, int]:
        operation = "account.password.change"
        with self._lock:
            account, current_session, timestamp = self._require_current_session(
                principal_id=principal_id,
                current_token_hash=current_token_hash,
                request_id=request_id,
            )
            replay = self._repeat_account_command(
                principal_id, operation, idempotency_key, request_fingerprint
            )
            if replay is not None:
                return replay
            if account.account_revision != expected_revision:
                raise _account_revision_conflict(account.account_revision)
            if not secrets.compare_digest(account.password_hash, expected_password_hash):
                raise _account_revision_conflict(account.account_revision)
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
            if current_session.revoked_at is not None:
                raise _session_invalid()
            next_credential_revision = account.credential_revision + 1
            updated = AccountCredential(
                principal=account.principal,
                canonical_username=account.canonical_username,
                password_hash=new_password_hash,
                capability_revision=account.capability_revision,
                account_revision=account.account_revision + 1,
                credential_revision=next_credential_revision,
                updated_at=timestamp,
                password_changed_at=timestamp,
                recovery_email=account.recovery_email,
            )
            self._accounts[principal_id] = updated
            other_sessions_revoked = 0
            for token_hash, session in self._sessions.items():
                if session.principal_id != principal_id or session.revoked_at is not None:
                    continue
                if token_hash == current_token_hash:
                    session.credential_revision = next_credential_revision
                    continue
                session.revoked_at = timestamp
                session.revocation_reason = "PASSWORD_CHANGED"
                other_sessions_revoked += 1
                self._append_audit(
                    scope_kind="PLATFORM",
                    project_id=None,
                    actor_id=principal_id,
                    action="auth.session.revoked",
                    resource_type="session",
                    resource_id=session.session_id,
                    request_id=request_id,
                    outcome="SUCCEEDED",
                    safe_details={"reason": "PASSWORD_CHANGED"},
                    occurred_at=timestamp,
                )
            profile = self._profile_record(updated)
            self._remember_account_command(
                principal_id,
                operation,
                idempotency_key,
                request_fingerprint,
                profile,
                other_sessions_revoked,
            )
            self._append_audit(
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=principal_id,
                action="auth.password.changed",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"other_sessions_revoked": other_sessions_revoked},
                occurred_at=timestamp,
            )
            return profile, other_sessions_revoked

    def issue_recovery_email_verification(
        self,
        *,
        principal_id: str,
        recovery_email: str,
        token_hash: str,
        expires_at: datetime,
        request_id: str,
    ) -> None:
        with self._lock:
            account = self._accounts.get(principal_id)
            if account is None or account.principal.status is not AccountStatus.ACTIVE:
                raise _not_found("account")
            if any(
                other.principal.principal_id != principal_id
                and other.recovery_email == recovery_email
                for other in self._accounts.values()
            ):
                raise problem(
                    status=409,
                    code="RECOVERY_EMAIL_CONFLICT",
                    title="Recovery email conflict",
                    detail="The recovery email cannot be assigned to this account.",
                )
            timestamp = _utc_timestamp(self._clock)
            if expires_at <= timestamp:
                raise ValueError("recovery email verification expiry must be in the future")
            self._consume_active_security_challenges(
                principal_id=principal_id,
                purpose="RECOVERY_EMAIL_VERIFY",
                timestamp=timestamp,
            )
            self._account_security_challenges[token_hash] = _AccountSecurityChallengeRecord(
                principal_id=principal_id,
                purpose="RECOVERY_EMAIL_VERIFY",
                target_email=recovery_email,
                credential_revision=account.credential_revision,
                token_hash=token_hash,
                created_at=timestamp,
                expires_at=expires_at,
            )
            self._append_audit(
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=principal_id,
                action="auth.recovery_email.verification_requested",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={},
                occurred_at=timestamp,
            )

    def confirm_recovery_email(
        self,
        *,
        principal_id: str,
        token_hash: str,
        now: datetime,
        request_id: str,
    ) -> str | None:
        with self._lock:
            challenge = self._account_security_challenges.get(token_hash)
            account = self._accounts.get(principal_id)
            if (
                challenge is None
                or account is None
                or challenge.principal_id != principal_id
                or challenge.purpose != "RECOVERY_EMAIL_VERIFY"
                or challenge.consumed_at is not None
                or challenge.expires_at <= now
                or account.principal.status is not AccountStatus.ACTIVE
                or challenge.credential_revision != account.credential_revision
            ):
                return None
            if any(
                other.principal.principal_id != principal_id
                and other.recovery_email == challenge.target_email
                for other in self._accounts.values()
            ):
                return None
            challenge.consumed_at = now
            self._consume_active_security_challenges(
                principal_id=principal_id,
                purpose="PASSWORD_RECOVERY",
                timestamp=now,
            )
            self._accounts[principal_id] = AccountCredential(
                principal=account.principal,
                canonical_username=account.canonical_username,
                password_hash=account.password_hash,
                capability_revision=account.capability_revision,
                account_revision=account.account_revision + 1,
                credential_revision=account.credential_revision,
                updated_at=now,
                password_changed_at=account.password_changed_at,
                recovery_email=challenge.target_email,
            )
            self._append_audit(
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=principal_id,
                action="auth.recovery_email.configured",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={},
                occurred_at=now,
            )
            return challenge.target_email

    def issue_password_recovery(
        self,
        *,
        canonical_identifier: str,
        token_hash: str,
        expires_at: datetime,
        request_id: str,
    ) -> PasswordRecoveryTarget | None:
        with self._lock:
            account = next(
                (
                    candidate
                    for candidate in self._accounts.values()
                    if candidate.canonical_username == canonical_identifier
                    or candidate.recovery_email == canonical_identifier
                ),
                None,
            )
            if (
                account is None
                or account.principal.status is not AccountStatus.ACTIVE
                or account.recovery_email is None
            ):
                return None
            timestamp = _utc_timestamp(self._clock)
            if expires_at <= timestamp:
                raise ValueError("password recovery expiry must be in the future")
            principal_id = account.principal.principal_id
            self._consume_active_security_challenges(
                principal_id=principal_id,
                purpose="PASSWORD_RECOVERY",
                timestamp=timestamp,
            )
            self._account_security_challenges[token_hash] = _AccountSecurityChallengeRecord(
                principal_id=principal_id,
                purpose="PASSWORD_RECOVERY",
                target_email=account.recovery_email,
                credential_revision=account.credential_revision,
                token_hash=token_hash,
                created_at=timestamp,
                expires_at=expires_at,
            )
            self._append_audit(
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=principal_id,
                action="auth.password_recovery.requested",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={},
                occurred_at=timestamp,
            )
            return PasswordRecoveryTarget(
                principal_id=principal_id,
                display_username=account.principal.username,
                recovery_email=account.recovery_email,
            )

    def password_recovery_credential(
        self,
        *,
        token_hash: str,
        now: datetime,
    ) -> PasswordRecoveryCredential | None:
        with self._lock:
            challenge = self._account_security_challenges.get(token_hash)
            if (
                challenge is None
                or challenge.purpose != "PASSWORD_RECOVERY"
                or challenge.consumed_at is not None
                or challenge.expires_at <= now
            ):
                return None
            account = self._accounts.get(challenge.principal_id)
            if (
                account is None
                or account.principal.status is not AccountStatus.ACTIVE
                or challenge.credential_revision != account.credential_revision
            ):
                return None
            return PasswordRecoveryCredential(
                principal_id=account.principal.principal_id,
                canonical_username=account.canonical_username,
                password_hash=account.password_hash,
            )

    def complete_password_recovery(
        self,
        *,
        token_hash: str,
        expected_password_hash: str,
        new_password_hash: str,
        now: datetime,
        request_id: str,
    ) -> int | None:
        with self._lock:
            challenge = self._account_security_challenges.get(token_hash)
            if (
                challenge is None
                or challenge.purpose != "PASSWORD_RECOVERY"
                or challenge.consumed_at is not None
                or challenge.expires_at <= now
            ):
                return None
            account = self._accounts.get(challenge.principal_id)
            if (
                account is None
                or account.principal.status is not AccountStatus.ACTIVE
                or challenge.credential_revision != account.credential_revision
                or not secrets.compare_digest(account.password_hash, expected_password_hash)
            ):
                return None
            challenge.consumed_at = now
            principal_id = account.principal.principal_id
            self._accounts[principal_id] = AccountCredential(
                principal=account.principal,
                canonical_username=account.canonical_username,
                password_hash=new_password_hash,
                capability_revision=account.capability_revision,
                account_revision=account.account_revision + 1,
                credential_revision=account.credential_revision + 1,
                updated_at=now,
                password_changed_at=now,
                recovery_email=account.recovery_email,
            )
            sessions_revoked = 0
            for session in self._sessions.values():
                if session.principal_id != principal_id or session.revoked_at is not None:
                    continue
                session.revoked_at = now
                session.revocation_reason = "PASSWORD_RECOVERED"
                sessions_revoked += 1
                self._append_audit(
                    scope_kind="PLATFORM",
                    project_id=None,
                    actor_id=principal_id,
                    action="auth.session.revoked",
                    resource_type="session",
                    resource_id=session.session_id,
                    request_id=request_id,
                    outcome="SUCCEEDED",
                    safe_details={"reason": "PASSWORD_RECOVERED"},
                    occurred_at=now,
                )
            self._consume_active_security_challenges(
                principal_id=principal_id,
                purpose="PASSWORD_RECOVERY",
                timestamp=now,
            )
            self._append_audit(
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=principal_id,
                action="auth.password.recovered",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"sessions_revoked": sessions_revoked},
                occurred_at=now,
            )
            return sessions_revoked
