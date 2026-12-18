"""PostgreSQL managed-account administration repository methods."""

from __future__ import annotations

from typing import Any, cast
from uuid import uuid4

from hc_data_platform.core.errors import problem

from ..access_models import (
    AccountStatus,
)
from ..admin_accounts import (
    ManagedAccount,
    ManagedAccountPage,
    ManagedAccountState,
    PlatformAccountRole,
)
from .access_postgres_support import (
    _MANAGED_ACCOUNT_COLUMNS,
    _managed_account,
    _PostgresAccessBase,
    _row,
)


class _PostgresAdminAccountsMixin(_PostgresAccessBase):
    def list_managed_accounts(
        self,
        *,
        query: str | None,
        state: ManagedAccountState | None,
        role: PlatformAccountRole | None,
        page: int,
        page_size: int,
    ) -> ManagedAccountPage:
        conditions: list[str] = []
        parameters: list[object] = []
        if query is not None:
            conditions.append(
                """(
                    account.principal_id::text = %s
                    OR account.canonical_username ILIKE %s
                    OR account.display_username ILIKE %s
                    OR account.display_name ILIKE %s
                    OR account.recovery_email ILIKE %s
                )"""
            )
            pattern = f"%{query}%"
            parameters.extend((query, pattern, pattern, pattern, pattern))
        if state is ManagedAccountState.DELETED:
            conditions.append("account.deleted_at IS NOT NULL")
        elif state is not None:
            conditions.extend(("account.deleted_at IS NULL", "account.status = %s"))
            parameters.append(state.value)
        else:
            conditions.append("account.deleted_at IS NULL")
        if role is not None:
            role_operator = "EXISTS" if role is PlatformAccountRole.PLATFORM_ADMIN else "NOT EXISTS"
            conditions.append(
                f"""{role_operator} (
                    SELECT 1
                    FROM access_control.platform_capability_grants role_grant
                    WHERE role_grant.principal_id = account.principal_id
                      AND role_grant.capability_key = 'platform.admin'
                      AND role_grant.active
                )"""
            )
        where = " AND ".join(conditions)
        with self._db() as (_, cursor):
            cursor.execute(
                f"SELECT count(*) AS total FROM access_control.accounts account WHERE {where}",
                tuple(parameters),
            )
            raw_total = cursor.fetchone()
            total = 0 if raw_total is None else int(cast(Any, _row(cursor, raw_total)["total"]))
            cursor.execute(
                f"""
                SELECT {_MANAGED_ACCOUNT_COLUMNS}
                FROM access_control.accounts account
                WHERE {where}
                ORDER BY account.updated_at DESC, account.principal_id DESC
                LIMIT %s OFFSET %s
                """,
                (*parameters, page_size, (page - 1) * page_size),
            )
            items = tuple(_managed_account(cursor, raw) for raw in cursor.fetchall())
            return ManagedAccountPage(
                items=items,
                page=page,
                page_size=page_size,
                total=total,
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
        connection = self._connection_factory()
        cursor = connection.cursor()
        principal_id = str(uuid4())
        try:
            cursor.execute(
                """
                INSERT INTO access_control.accounts (
                    principal_id, canonical_username, display_username, display_name,
                    status, password_hash, capability_revision, account_revision,
                    credential_revision, password_changed_at, recovery_email
                ) VALUES (
                    %s::uuid, %s, %s, %s, 'ACTIVE', %s, %s, 1, 1, now(), %s
                )
                """,
                (
                    principal_id,
                    canonical_username,
                    display_username,
                    display_name,
                    password_hash,
                    1 if platform_role is PlatformAccountRole.PLATFORM_ADMIN else 0,
                    recovery_email,
                ),
            )
            if platform_role is PlatformAccountRole.PLATFORM_ADMIN:
                self._set_platform_admin_grants(
                    cursor, principal_id=principal_id, actor_id=actor_id, enabled=True
                )
            self._audit(
                cursor,
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=actor_id,
                action="platform.account.created",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"platform_role": platform_role.value},
            )
            account = self._get_managed_account(cursor, principal_id)
            connection.commit()
            return account
        except Exception as exc:
            connection.rollback()
            if getattr(exc, "sqlstate", None) == "23505":
                raise problem(
                    status=409,
                    code="ACCOUNT_CREATE_CONFLICT",
                    title="Account could not be created",
                    detail="The username or recovery email is already in use.",
                ) from exc
            raise
        finally:
            cursor.close()
            connection.close()

    def set_managed_account_status(
        self,
        *,
        principal_id: str,
        target_status: AccountStatus,
        expected_revision: int,
        actor_id: str,
        request_id: str,
    ) -> ManagedAccount:
        with self._db() as (connection, cursor):
            self._lock_platform_admin_set(cursor)
            current = self._get_managed_account(cursor, principal_id, lock=True)
            self._require_managed_mutation(current, expected_revision)
            if current.state is ManagedAccountState(target_status.value):
                connection.commit()
                return current
            if (
                target_status is AccountStatus.DISABLED
                and current.platform_role is PlatformAccountRole.PLATFORM_ADMIN
            ):
                self._require_another_active_platform_admin(cursor, principal_id)
            cursor.execute(
                """
                UPDATE access_control.accounts
                SET status = %s,
                    disabled_at = CASE WHEN %s = 'DISABLED' THEN now() ELSE NULL END,
                    account_revision = account_revision + 1,
                    capability_revision = capability_revision + 1,
                    updated_at = now()
                WHERE principal_id = %s::uuid
                """,
                (target_status.value, target_status.value, principal_id),
            )
            if target_status is AccountStatus.DISABLED:
                self._revoke_account_sessions(cursor, principal_id)
            self._audit(
                cursor,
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
            )
            account = self._get_managed_account(cursor, principal_id)
            connection.commit()
            return account

    def set_managed_account_role(
        self,
        *,
        principal_id: str,
        platform_role: PlatformAccountRole,
        expected_revision: int,
        actor_id: str,
        request_id: str,
    ) -> ManagedAccount:
        with self._db() as (connection, cursor):
            self._lock_platform_admin_set(cursor)
            current = self._get_managed_account(cursor, principal_id, lock=True)
            self._require_managed_mutation(current, expected_revision)
            if current.platform_role is platform_role:
                connection.commit()
                return current
            if current.platform_role is PlatformAccountRole.PLATFORM_ADMIN:
                self._require_another_active_platform_admin(cursor, principal_id)
            self._set_platform_admin_grants(
                cursor,
                principal_id=principal_id,
                actor_id=actor_id,
                enabled=platform_role is PlatformAccountRole.PLATFORM_ADMIN,
            )
            cursor.execute(
                """
                UPDATE access_control.accounts
                SET account_revision = account_revision + 1,
                    capability_revision = capability_revision + 1,
                    updated_at = now()
                WHERE principal_id = %s::uuid
                """,
                (principal_id,),
            )
            self._revoke_account_sessions(cursor, principal_id)
            self._audit(
                cursor,
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=actor_id,
                action="platform.account.role_changed",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"platform_role": platform_role.value},
            )
            account = self._get_managed_account(cursor, principal_id)
            connection.commit()
            return account

    def reset_managed_account_password(
        self,
        *,
        principal_id: str,
        new_password_hash: str,
        expected_revision: int,
        actor_id: str,
        request_id: str,
    ) -> tuple[ManagedAccount, int]:
        with self._db() as (connection, cursor):
            current = self._get_managed_account(cursor, principal_id, lock=True)
            self._require_managed_mutation(current, expected_revision)
            revoked = self._revoke_account_sessions(cursor, principal_id)
            cursor.execute(
                """
                UPDATE access_control.accounts
                SET password_hash = %s,
                    credential_revision = credential_revision + 1,
                    capability_revision = capability_revision + 1,
                    account_revision = account_revision + 1,
                    password_changed_at = now(),
                    updated_at = now()
                WHERE principal_id = %s::uuid
                """,
                (new_password_hash, principal_id),
            )
            self._audit(
                cursor,
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=actor_id,
                action="platform.account.password_reset",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"sessions_revoked": revoked},
            )
            account = self._get_managed_account(cursor, principal_id)
            connection.commit()
            return account, revoked

    def delete_managed_account(
        self,
        *,
        principal_id: str,
        expected_revision: int,
        actor_id: str,
        request_id: str,
    ) -> None:
        with self._db() as (connection, cursor):
            self._lock_platform_admin_set(cursor)
            current = self._get_managed_account(cursor, principal_id, lock=True)
            self._require_managed_mutation(current, expected_revision)
            if current.platform_role is PlatformAccountRole.PLATFORM_ADMIN:
                self._require_another_active_platform_admin(cursor, principal_id)
            self._revoke_account_sessions(cursor, principal_id)
            self._set_platform_admin_grants(
                cursor, principal_id=principal_id, actor_id=actor_id, enabled=False
            )
            cursor.execute(
                """
                UPDATE access_control.accounts
                SET status = 'DISABLED', disabled_at = COALESCE(disabled_at, now()),
                    deleted_at = now(), account_revision = account_revision + 1,
                    capability_revision = capability_revision + 1, updated_at = now()
                WHERE principal_id = %s::uuid
                """,
                (principal_id,),
            )
            self._audit(
                cursor,
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=actor_id,
                action="platform.account.deleted",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"deletion_mode": "SOFT"},
            )
            connection.commit()
