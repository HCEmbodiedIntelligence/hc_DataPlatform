"""In-memory platform managed-account administration mixin."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from uuid import uuid4

from hc_data_platform.core.errors import problem

from ..access_models import (
    AccountCredential,
    AccountPrincipal,
    AccountStatus,
)
from ..access_repository import (
    _account_revision_conflict,
    _last_platform_admin_conflict,
    _not_found,
    _utc_timestamp,
)
from ..admin_accounts import (
    ManagedAccount,
    ManagedAccountPage,
    ManagedAccountState,
    PlatformAccountRole,
    recovery_email_hint,
)
from ..capabilities import (
    PLATFORM_ADMIN_CAPABILITIES,
)


class _MemoryAdminMixin:
    def list_managed_accounts(
        self,
        *,
        query: str | None,
        state: ManagedAccountState | None,
        role: PlatformAccountRole | None,
        page: int,
        page_size: int,
    ) -> ManagedAccountPage:
        with self._lock:
            normalized_query = query.casefold() if query is not None else None
            items = [
                self._managed_account(account)
                for account in self._accounts.values()
                if self._managed_account_matches(
                    account,
                    query=normalized_query,
                    state=state,
                    role=role,
                )
            ]
            items.sort(key=lambda item: (item.updated_at, item.principal_id), reverse=True)
            start = (page - 1) * page_size
            return ManagedAccountPage(
                items=tuple(items[start : start + page_size]),
                page=page,
                page_size=page_size,
                total=len(items),
            )

    def create_managed_account(
        self,
        *,
        canonical_username: str,
        display_username: str,
        display_name: str,
        password_hash: str,
        recovery_email: str | None,
        platform_role: PlatformAccountRole,
        actor_id: str,
        request_id: str,
    ) -> ManagedAccount:
        with self._lock:
            if canonical_username in self._username_index or (
                recovery_email is not None
                and any(item.recovery_email == recovery_email for item in self._accounts.values())
            ):
                raise problem(
                    status=409,
                    code="ACCOUNT_CREATE_CONFLICT",
                    title="Account could not be created",
                    detail="The username or recovery email is already in use.",
                )
            timestamp = _utc_timestamp(self._clock)
            principal_id = str(uuid4())
            principal = AccountPrincipal(
                principal_id=principal_id,
                username=display_username,
                display_name=display_name,
                status=AccountStatus.ACTIVE,
                created_at=timestamp,
            )
            account = AccountCredential(
                principal=principal,
                canonical_username=canonical_username,
                password_hash=password_hash,
                capability_revision=1 if platform_role is PlatformAccountRole.PLATFORM_ADMIN else 0,
                account_revision=1,
                credential_revision=1,
                updated_at=timestamp,
                password_changed_at=timestamp,
                recovery_email=recovery_email,
            )
            self._accounts[principal_id] = account
            self._username_index[canonical_username] = principal_id
            if platform_role is PlatformAccountRole.PLATFORM_ADMIN:
                self._platform_capabilities[principal_id] = set(PLATFORM_ADMIN_CAPABILITIES)
            self._append_audit(
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=actor_id,
                action="platform.account.created",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"platform_role": platform_role.value},
                occurred_at=timestamp,
            )
            return self._managed_account(account)

    def set_managed_account_status(
        self,
        *,
        principal_id: str,
        target_status: AccountStatus,
        expected_revision: int,
        actor_id: str,
        request_id: str,
    ) -> ManagedAccount:
        with self._lock:
            account = self._active_managed_credential(principal_id)
            self._require_expected_account_revision(account, expected_revision)
            if account.principal.status is target_status:
                return self._managed_account(account)
            if (
                target_status is AccountStatus.DISABLED
                and self._is_platform_admin(principal_id)
                and self._active_platform_admin_count() <= 1
            ):
                raise _last_platform_admin_conflict()
            timestamp = _utc_timestamp(self._clock)
            updated = replace(
                account,
                principal=account.principal.model_copy(update={"status": target_status}),
                capability_revision=account.capability_revision + 1,
                account_revision=account.account_revision + 1,
                updated_at=timestamp,
            )
            self._accounts[principal_id] = updated
            if target_status is AccountStatus.DISABLED:
                self._revoke_managed_sessions(principal_id, timestamp)
            self._append_audit(
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=actor_id,
                action=(
                    "platform.account.disabled"
                    if target_status is AccountStatus.DISABLED
                    else "platform.account.enabled"
                ),
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                occurred_at=timestamp,
            )
            return self._managed_account(updated)

    def set_managed_account_role(
        self,
        *,
        principal_id: str,
        platform_role: PlatformAccountRole,
        expected_revision: int,
        actor_id: str,
        request_id: str,
    ) -> ManagedAccount:
        with self._lock:
            account = self._active_managed_credential(principal_id)
            self._require_expected_account_revision(account, expected_revision)
            current_role = self._platform_role(principal_id)
            if current_role is platform_role:
                return self._managed_account(account)
            if (
                current_role is PlatformAccountRole.PLATFORM_ADMIN
                and self._active_platform_admin_count() <= 1
            ):
                raise _last_platform_admin_conflict()
            if platform_role is PlatformAccountRole.PLATFORM_ADMIN:
                self._platform_capabilities[principal_id] = set(PLATFORM_ADMIN_CAPABILITIES)
            else:
                self._platform_capabilities.pop(principal_id, None)
            timestamp = _utc_timestamp(self._clock)
            updated = replace(
                account,
                capability_revision=account.capability_revision + 1,
                account_revision=account.account_revision + 1,
                updated_at=timestamp,
            )
            self._accounts[principal_id] = updated
            self._revoke_managed_sessions(principal_id, timestamp)
            self._append_audit(
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=actor_id,
                action="platform.account.role_changed",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"platform_role": platform_role.value},
                occurred_at=timestamp,
            )
            return self._managed_account(updated)

    def reset_managed_account_password(
        self,
        *,
        principal_id: str,
        new_password_hash: str,
        expected_revision: int,
        actor_id: str,
        request_id: str,
    ) -> tuple[ManagedAccount, int]:
        with self._lock:
            account = self._active_managed_credential(principal_id)
            self._require_expected_account_revision(account, expected_revision)
            timestamp = _utc_timestamp(self._clock)
            revoked = self._revoke_managed_sessions(principal_id, timestamp)
            updated = replace(
                account,
                password_hash=new_password_hash,
                capability_revision=account.capability_revision + 1,
                account_revision=account.account_revision + 1,
                credential_revision=account.credential_revision + 1,
                updated_at=timestamp,
                password_changed_at=timestamp,
            )
            self._accounts[principal_id] = updated
            self._append_audit(
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=actor_id,
                action="platform.account.password_reset",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"sessions_revoked": revoked},
                occurred_at=timestamp,
            )
            return self._managed_account(updated), revoked

    def delete_managed_account(
        self,
        *,
        principal_id: str,
        expected_revision: int,
        actor_id: str,
        request_id: str,
    ) -> None:
        with self._lock:
            account = self._active_managed_credential(principal_id)
            self._require_expected_account_revision(account, expected_revision)
            if self._is_platform_admin(principal_id) and self._active_platform_admin_count() <= 1:
                raise _last_platform_admin_conflict()
            timestamp = _utc_timestamp(self._clock)
            self._revoke_managed_sessions(principal_id, timestamp)
            self._platform_capabilities.pop(principal_id, None)
            updated = replace(
                account,
                principal=account.principal.model_copy(update={"status": AccountStatus.DISABLED}),
                capability_revision=account.capability_revision + 1,
                account_revision=account.account_revision + 1,
                updated_at=timestamp,
            )
            self._accounts[principal_id] = updated
            self._deleted_accounts[principal_id] = timestamp
            self._append_audit(
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=actor_id,
                action="platform.account.deleted",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"deletion_mode": "SOFT"},
                occurred_at=timestamp,
            )

    def grant_platform_admin_for_test(self, principal_id: str) -> None:
        """Testing seam for issuing the global platform-admin bundle."""

        with self._lock:
            account = self._active_managed_credential(principal_id)
            self._platform_capabilities[principal_id] = set(PLATFORM_ADMIN_CAPABILITIES)
            self._accounts[principal_id] = replace(
                account, capability_revision=account.capability_revision + 1
            )

    def _managed_account_matches(
        self,
        account: AccountCredential,
        *,
        query: str | None,
        state: ManagedAccountState | None,
        role: PlatformAccountRole | None,
    ) -> bool:
        item = self._managed_account(account)
        if state is not None and item.state is not state:
            return False
        if state is None and item.state is ManagedAccountState.DELETED:
            return False
        if role is not None and item.platform_role is not role:
            return False
        if query is None:
            return True
        fields = (
            item.principal_id,
            item.username,
            item.display_name,
            account.recovery_email or "",
        )
        return any(query in field.casefold() for field in fields)

    def _managed_account(self, account: AccountCredential) -> ManagedAccount:
        principal_id = account.principal.principal_id
        deleted_at = self._deleted_accounts.get(principal_id)
        if deleted_at is not None:
            state = ManagedAccountState.DELETED
        else:
            state = ManagedAccountState(account.principal.status.value)
        active_session_count = sum(
            1
            for session in self._sessions.values()
            if session.principal_id == principal_id and session.revoked_at is None
        )
        return ManagedAccount(
            principal_id=principal_id,
            username=account.principal.username,
            display_name=account.principal.display_name,
            state=state,
            platform_role=self._platform_role(principal_id),
            recovery_email_configured=account.recovery_email is not None,
            recovery_email_hint=recovery_email_hint(account.recovery_email),
            active_session_count=active_session_count,
            created_at=account.principal.created_at,
            updated_at=account.updated_at,
            password_changed_at=account.password_changed_at,
            deleted_at=deleted_at,
            revision=account.account_revision,
            etag=f'"v{account.account_revision}"',
        )

    def _active_managed_credential(self, principal_id: str) -> AccountCredential:
        account = self._accounts.get(principal_id)
        if account is None or principal_id in self._deleted_accounts:
            raise _not_found("account")
        return account

    @staticmethod
    def _require_expected_account_revision(
        account: AccountCredential, expected_revision: int
    ) -> None:
        if account.account_revision != expected_revision:
            raise _account_revision_conflict(account.account_revision)

    def _platform_role(self, principal_id: str) -> PlatformAccountRole:
        return (
            PlatformAccountRole.PLATFORM_ADMIN
            if PLATFORM_ADMIN_CAPABILITIES.issubset(
                self._platform_capabilities.get(principal_id, set())
            )
            else PlatformAccountRole.USER
        )

    def _is_platform_admin(self, principal_id: str) -> bool:
        return self._platform_role(principal_id) is PlatformAccountRole.PLATFORM_ADMIN

    def _active_platform_admin_count(self) -> int:
        return sum(
            1
            for principal_id, account in self._accounts.items()
            if principal_id not in self._deleted_accounts
            and account.principal.status is AccountStatus.ACTIVE
            and self._is_platform_admin(principal_id)
        )

    def _revoke_managed_sessions(self, principal_id: str, timestamp: datetime) -> int:
        revoked = 0
        for session in self._sessions.values():
            if session.principal_id == principal_id and session.revoked_at is None:
                session.revoked_at = timestamp
                session.revocation_reason = "ADMIN_REVOKED"
                revoked += 1
        return revoked
