"""PostgreSQL password-recovery and email-verification repository methods."""

from __future__ import annotations

import secrets
from datetime import datetime
from typing import Any, cast
from uuid import uuid4

from hc_data_platform.core.errors import problem

from ..access_repository import (
    _not_found,
)
from ..recovery import PasswordRecoveryCredential, PasswordRecoveryTarget
from .access_postgres_support import (
    _PostgresAccessBase,
    _row,
)


class _PostgresRecoveryMixin(_PostgresAccessBase):
    def issue_recovery_email_verification(
        self,
        *,
        principal_id: str,
        recovery_email: str,
        token_hash: str,
        expires_at: datetime,
        request_id: str,
    ) -> None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT status, credential_revision
                FROM access_control.accounts
                WHERE principal_id = %s::uuid
                FOR UPDATE
                """,
                (principal_id,),
            )
            raw = cursor.fetchone()
            if raw is None or str(_row(cursor, raw)["status"]) != "ACTIVE":
                raise _not_found("account")
            credential_revision = int(cast(Any, _row(cursor, raw)["credential_revision"]))
            cursor.execute(
                """
                SELECT 1
                FROM access_control.accounts
                WHERE recovery_email = %s AND principal_id <> %s::uuid
                """,
                (recovery_email, principal_id),
            )
            if cursor.fetchone() is not None:
                raise problem(
                    status=409,
                    code="RECOVERY_EMAIL_CONFLICT",
                    title="Recovery email conflict",
                    detail="The recovery email cannot be assigned to this account.",
                )
            timestamp = self._database_timestamp(cursor)
            if expires_at <= timestamp:
                raise ValueError("recovery email verification expiry must be in the future")
            cursor.execute(
                """
                UPDATE access_control.account_security_challenges
                SET consumed_at = %s
                WHERE principal_id = %s::uuid
                  AND purpose = 'RECOVERY_EMAIL_VERIFY'
                  AND consumed_at IS NULL
                """,
                (timestamp, principal_id),
            )
            cursor.execute(
                """
                INSERT INTO access_control.account_security_challenges (
                    challenge_id, principal_id, purpose, target_email, token_hash,
                    credential_revision, created_at, expires_at, created_request_id
                ) VALUES (
                    %s::uuid, %s::uuid, 'RECOVERY_EMAIL_VERIFY', %s, %s, %s, %s, %s, %s
                )
                """,
                (
                    str(uuid4()),
                    principal_id,
                    recovery_email,
                    token_hash,
                    credential_revision,
                    timestamp,
                    expires_at,
                    request_id,
                ),
            )
            self._audit(
                cursor,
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
            connection.commit()

    def confirm_recovery_email(
        self,
        *,
        principal_id: str,
        token_hash: str,
        now: datetime,
        request_id: str,
    ) -> str | None:
        with self._db() as (connection, cursor):
            try:
                cursor.execute(
                    """
                    SELECT challenge.target_email
                    FROM access_control.account_security_challenges AS challenge
                    JOIN access_control.accounts AS account
                      ON account.principal_id = challenge.principal_id
                    WHERE challenge.principal_id = %s::uuid
                      AND challenge.token_hash = %s
                      AND challenge.purpose = 'RECOVERY_EMAIL_VERIFY'
                      AND challenge.consumed_at IS NULL
                      AND challenge.expires_at > %s
                      AND account.status = 'ACTIVE'
                      AND account.credential_revision = challenge.credential_revision
                    FOR UPDATE OF challenge, account
                    """,
                    (principal_id, token_hash, now),
                )
                raw = cursor.fetchone()
                if raw is None:
                    connection.rollback()
                    return None
                recovery_email = str(_row(cursor, raw)["target_email"])
                cursor.execute(
                    """
                    UPDATE access_control.accounts
                    SET recovery_email = %s,
                        account_revision = account_revision + 1,
                        updated_at = %s
                    WHERE principal_id = %s::uuid
                    """,
                    (recovery_email, now, principal_id),
                )
                cursor.execute(
                    """
                    UPDATE access_control.account_security_challenges
                    SET consumed_at = %s
                    WHERE principal_id = %s::uuid
                      AND consumed_at IS NULL
                      AND (token_hash = %s OR purpose = 'PASSWORD_RECOVERY')
                    """,
                    (now, principal_id, token_hash),
                )
                self._audit(
                    cursor,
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
                connection.commit()
                return recovery_email
            except Exception as exc:
                connection.rollback()
                if getattr(exc, "sqlstate", None) == "23505":
                    return None
                raise

    def issue_password_recovery(
        self,
        *,
        canonical_identifier: str,
        token_hash: str,
        expires_at: datetime,
        request_id: str,
    ) -> PasswordRecoveryTarget | None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT principal_id::text AS principal_id,
                       display_username, recovery_email, credential_revision
                FROM access_control.accounts
                WHERE status = 'ACTIVE'
                  AND recovery_email IS NOT NULL
                  AND (canonical_username = %s OR recovery_email = %s)
                FOR UPDATE
                """,
                (canonical_identifier, canonical_identifier),
            )
            raw = cursor.fetchone()
            if raw is None:
                connection.rollback()
                return None
            values = _row(cursor, raw)
            principal_id = str(values["principal_id"])
            recovery_email = str(values["recovery_email"])
            credential_revision = int(cast(Any, values["credential_revision"]))
            timestamp = self._database_timestamp(cursor)
            if expires_at <= timestamp:
                raise ValueError("password recovery expiry must be in the future")
            cursor.execute(
                """
                UPDATE access_control.account_security_challenges
                SET consumed_at = %s
                WHERE principal_id = %s::uuid
                  AND purpose = 'PASSWORD_RECOVERY'
                  AND consumed_at IS NULL
                """,
                (timestamp, principal_id),
            )
            cursor.execute(
                """
                INSERT INTO access_control.account_security_challenges (
                    challenge_id, principal_id, purpose, target_email, token_hash,
                    credential_revision, created_at, expires_at, created_request_id
                ) VALUES (
                    %s::uuid, %s::uuid, 'PASSWORD_RECOVERY', %s, %s, %s, %s, %s, %s
                )
                """,
                (
                    str(uuid4()),
                    principal_id,
                    recovery_email,
                    token_hash,
                    credential_revision,
                    timestamp,
                    expires_at,
                    request_id,
                ),
            )
            self._audit(
                cursor,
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
            connection.commit()
            return PasswordRecoveryTarget(
                principal_id=principal_id,
                display_username=str(values["display_username"]),
                recovery_email=recovery_email,
            )

    def password_recovery_credential(
        self,
        *,
        token_hash: str,
        now: datetime,
    ) -> PasswordRecoveryCredential | None:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT account.principal_id::text AS principal_id,
                       account.canonical_username, account.password_hash
                FROM access_control.account_security_challenges AS challenge
                JOIN access_control.accounts AS account
                  ON account.principal_id = challenge.principal_id
                WHERE challenge.token_hash = %s
                  AND challenge.purpose = 'PASSWORD_RECOVERY'
                  AND challenge.consumed_at IS NULL
                  AND challenge.expires_at > %s
                  AND account.status = 'ACTIVE'
                  AND account.credential_revision = challenge.credential_revision
                """,
                (token_hash, now),
            )
            raw = cursor.fetchone()
            if raw is None:
                return None
            values = _row(cursor, raw)
            return PasswordRecoveryCredential(
                principal_id=str(values["principal_id"]),
                canonical_username=str(values["canonical_username"]),
                password_hash=str(values["password_hash"]),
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
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT account.principal_id::text AS principal_id,
                       account.password_hash, account.credential_revision
                FROM access_control.account_security_challenges AS challenge
                JOIN access_control.accounts AS account
                  ON account.principal_id = challenge.principal_id
                WHERE challenge.token_hash = %s
                  AND challenge.purpose = 'PASSWORD_RECOVERY'
                  AND challenge.consumed_at IS NULL
                  AND challenge.expires_at > %s
                  AND account.status = 'ACTIVE'
                  AND account.credential_revision = challenge.credential_revision
                FOR UPDATE OF challenge, account
                """,
                (token_hash, now),
            )
            raw = cursor.fetchone()
            if raw is None:
                connection.rollback()
                return None
            values = _row(cursor, raw)
            if not secrets.compare_digest(str(values["password_hash"]), expected_password_hash):
                connection.rollback()
                return None
            principal_id = str(values["principal_id"])
            cursor.execute(
                """
                SELECT session_id
                FROM access_control.sessions
                WHERE principal_id = %s::uuid AND revoked_at IS NULL
                ORDER BY session_id
                FOR UPDATE
                """,
                (principal_id,),
            )
            cursor.fetchall()
            cursor.execute(
                """
                UPDATE access_control.account_security_challenges
                SET consumed_at = %s
                WHERE principal_id = %s::uuid
                  AND purpose = 'PASSWORD_RECOVERY'
                  AND consumed_at IS NULL
                """,
                (now, principal_id),
            )
            cursor.execute(
                """
                UPDATE access_control.accounts
                SET password_hash = %s,
                    credential_revision = credential_revision + 1,
                    account_revision = account_revision + 1,
                    password_changed_at = %s,
                    updated_at = %s
                WHERE principal_id = %s::uuid AND password_hash = %s
                """,
                (new_password_hash, now, now, principal_id, expected_password_hash),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                return None
            cursor.execute(
                """
                UPDATE access_control.sessions
                SET revoked_at = %s, revocation_reason = 'PASSWORD_RECOVERED'
                WHERE principal_id = %s::uuid AND revoked_at IS NULL
                RETURNING session_id::text AS session_id
                """,
                (now, principal_id),
            )
            revoked_session_ids = tuple(
                str(_row(cursor, item)["session_id"]) for item in cursor.fetchall()
            )
            for session_id in revoked_session_ids:
                self._audit(
                    cursor,
                    scope_kind="PLATFORM",
                    project_id=None,
                    actor_id=principal_id,
                    action="auth.session.revoked",
                    resource_type="session",
                    resource_id=session_id,
                    request_id=request_id,
                    outcome="SUCCEEDED",
                    safe_details={"reason": "PASSWORD_RECOVERED"},
                    occurred_at=now,
                )
            self._audit(
                cursor,
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=principal_id,
                action="auth.password.recovered",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={"sessions_revoked": len(revoked_session_ids)},
                occurred_at=now,
            )
            connection.commit()
            return len(revoked_session_ids)
