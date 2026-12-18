"""PostgreSQL account, recovery, and managed-account repository methods."""

from __future__ import annotations

import json
import secrets
from collections.abc import Mapping
from datetime import datetime
from typing import Any, cast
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
    _not_found,
    _session_invalid,
)
from ..admin_accounts import (
    ManagedAccount,
    ManagedAccountPage,
    ManagedAccountState,
    PlatformAccountRole,
)
from ..recovery import PasswordRecoveryCredential, PasswordRecoveryTarget
from .access_postgres_support import (
    _ACCOUNT_PROFILE_COLUMNS,
    _MANAGED_ACCOUNT_COLUMNS,
    _account_profile,
    _account_profile_from_payload,
    _managed_account,
    _PostgresAccessBase,
    _row,
)


class _PostgresAccountsMixin(_PostgresAccessBase):
    def register_account(
        self,
        *,
        canonical_username: str,
        display_username: str,
        password_hash: str,
        request_id: str,
    ) -> AccountPrincipal:
        connection = self._connection_factory()
        cursor = connection.cursor()
        principal_id = str(uuid4())
        try:
            # Serialize bootstrap with all account inserts. The existence check
            # includes disabled/deleted accounts, so registration never repairs
            # a missing admin by promoting an unrelated later registrant.
            cursor.execute("LOCK TABLE access_control.accounts IN SHARE ROW EXCLUSIVE MODE")
            cursor.execute("SELECT NOT EXISTS (SELECT 1 FROM access_control.accounts)")
            first_account = bool(cursor.fetchone()[0])
            cursor.execute(
                """
                INSERT INTO access_control.accounts (
                    principal_id, canonical_username, display_username, status,
                    display_name, password_hash, capability_revision,
                    account_revision, credential_revision, password_changed_at
                ) VALUES (%s::uuid, %s, %s, 'ACTIVE', %s, %s, %s, 1, 1, now())
                RETURNING principal_id::text AS principal_id,
                          display_username AS username, display_name, status, created_at
                """,
                (
                    principal_id,
                    canonical_username,
                    display_username,
                    display_username,
                    password_hash,
                    int(first_account),
                ),
            )
            raw = cursor.fetchone()
            if raw is None:
                raise RuntimeError("PostgreSQL did not return the registered account")
            principal = AccountPrincipal.model_validate(_row(cursor, raw))
            if first_account:
                self._set_platform_admin_grants(
                    cursor,
                    principal_id=principal_id,
                    actor_id="bootstrap:first-registration",
                    enabled=True,
                )
            self._audit(
                cursor,
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=principal_id,
                action="auth.registration.created",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                safe_details={
                    "empty_account": not first_account,
                    "bootstrap_admin": first_account,
                },
            )
            connection.commit()
            return principal
        except Exception as exc:
            connection.rollback()
            if getattr(exc, "sqlstate", None) == "23505":
                raise problem(
                    status=409,
                    code="ACCOUNT_REGISTRATION_CONFLICT",
                    title="Account registration conflict",
                    detail="The account could not be registered with these credentials.",
                ) from exc
            raise
        finally:
            cursor.close()
            connection.close()

    def credential_for_username(self, canonical_username: str) -> AccountCredential | None:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT principal_id::text AS principal_id, display_username AS username,
                       display_name, status, created_at, canonical_username, password_hash,
                       capability_revision, account_revision, credential_revision,
                       updated_at, password_changed_at, recovery_email
                FROM access_control.accounts
                WHERE canonical_username = %s
                """,
                (canonical_username,),
            )
            raw = cursor.fetchone()
            if raw is None:
                return None
            values = _row(cursor, raw)
            return AccountCredential(
                principal=AccountPrincipal(
                    principal_id=str(values["principal_id"]),
                    username=str(values["username"]),
                    display_name=str(values["display_name"]),
                    status=AccountStatus(str(values["status"])),
                    created_at=cast(datetime, values["created_at"]),
                ),
                canonical_username=str(values["canonical_username"]),
                password_hash=str(values["password_hash"]),
                capability_revision=int(cast(Any, values["capability_revision"])),
                account_revision=int(cast(Any, values["account_revision"])),
                credential_revision=int(cast(Any, values["credential_revision"])),
                updated_at=cast(datetime, values["updated_at"]),
                password_changed_at=cast(datetime, values["password_changed_at"]),
                recovery_email=cast(str | None, values["recovery_email"]),
            )

    def credential_for_principal(self, principal_id: str) -> AccountCredential | None:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT principal_id::text AS principal_id, display_username AS username,
                       display_name, status, created_at, canonical_username, password_hash,
                       capability_revision, account_revision, credential_revision,
                       updated_at, password_changed_at, recovery_email
                FROM access_control.accounts
                WHERE principal_id = %s::uuid
                """,
                (principal_id,),
            )
            raw = cursor.fetchone()
            if raw is None:
                return None
            values = _row(cursor, raw)
            return AccountCredential(
                principal=AccountPrincipal(
                    principal_id=str(values["principal_id"]),
                    username=str(values["username"]),
                    display_name=str(values["display_name"]),
                    status=AccountStatus(str(values["status"])),
                    created_at=cast(datetime, values["created_at"]),
                ),
                canonical_username=str(values["canonical_username"]),
                password_hash=str(values["password_hash"]),
                capability_revision=int(cast(Any, values["capability_revision"])),
                account_revision=int(cast(Any, values["account_revision"])),
                credential_revision=int(cast(Any, values["credential_revision"])),
                updated_at=cast(datetime, values["updated_at"]),
                password_changed_at=cast(datetime, values["password_changed_at"]),
                recovery_email=cast(str | None, values["recovery_email"]),
            )

    def upgrade_password_hash(
        self,
        *,
        principal_id: str,
        expected_password_hash: str,
        upgraded_password_hash: str,
        request_id: str,
    ) -> bool:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                UPDATE access_control.accounts
                SET password_hash = %s, updated_at = now()
                WHERE principal_id = %s::uuid AND password_hash = %s
                RETURNING principal_id::text AS principal_id
                """,
                (upgraded_password_hash, principal_id, expected_password_hash),
            )
            upgraded = cursor.fetchone() is not None
            if upgraded:
                self._audit(
                    cursor,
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
            connection.commit()
            return upgraded

    def get_account_profile(self, principal_id: str) -> AccountProfileRecord:
        with self._db() as (_, cursor):
            cursor.execute(
                f"""
                SELECT {_ACCOUNT_PROFILE_COLUMNS}
                FROM access_control.accounts
                WHERE principal_id = %s::uuid
                """,
                (principal_id,),
            )
            raw = cursor.fetchone()
            if raw is None:
                raise _not_found("account")
            return _account_profile(cursor, raw)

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
        with self._db() as (connection, cursor):
            if (
                self._lock_valid_mutation_session(
                    cursor,
                    principal_id=principal_id,
                    current_token_hash=current_token_hash,
                    request_id=request_id,
                )
                is None
            ):
                connection.commit()
                raise _session_invalid()
            cursor.execute(
                """
                SELECT request_fingerprint, result_payload
                FROM access_control.command_idempotency
                WHERE actor_id = %s AND operation = %s AND idempotency_key = %s
                """,
                (principal_id, operation, idempotency_key),
            )
            raw = cursor.fetchone()
            if raw is None:
                connection.commit()
                return None
            values = _row(cursor, raw)
            if not secrets.compare_digest(str(values["request_fingerprint"]), request_fingerprint):
                raise problem(
                    status=409,
                    code="IDEMPOTENCY_KEY_REUSED",
                    title="Idempotency key reused",
                    detail="The idempotency key was already used with a different request.",
                )
            payload = values["result_payload"]
            if payload is None:
                connection.commit()
                return None
            if isinstance(payload, str):
                payload = json.loads(payload)
            if not isinstance(payload, Mapping):
                raise RuntimeError("account idempotency result is not an object")
            profile = _account_profile_from_payload(cast(Mapping[str, object], payload["profile"]))
            connection.commit()
            return profile, int(cast(Any, payload.get("other_sessions_revoked", 0)))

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
        connection = self._connection_factory()
        cursor = connection.cursor()
        operation = "account.profile.update"
        try:
            locked = self._lock_valid_mutation_session(
                cursor,
                principal_id=principal_id,
                current_token_hash=current_token_hash,
                request_id=request_id,
            )
            if locked is None:
                connection.commit()
                raise _session_invalid()
            _, _, timestamp, _ = locked
            replay = self._begin_account_idempotency(
                cursor,
                principal_id,
                operation,
                idempotency_key,
                request_fingerprint,
            )
            if replay is not None:
                profile = _account_profile_from_payload(
                    cast(Mapping[str, object], replay["profile"])
                )
                connection.commit()
                return profile
            cursor.execute(
                f"""
                UPDATE access_control.accounts
                SET display_name = %s, updated_at = %s,
                    account_revision = account_revision + 1
                WHERE principal_id = %s::uuid AND account_revision = %s
                RETURNING {_ACCOUNT_PROFILE_COLUMNS}
                """,
                (display_name, timestamp, principal_id, expected_revision),
            )
            raw = cursor.fetchone()
            if raw is None:
                raise _account_revision_conflict(
                    self._current_account_revision(cursor, principal_id)
                )
            profile = _account_profile(cursor, raw)
            self._audit(
                cursor,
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
            self._finish_account_idempotency(
                cursor,
                principal_id,
                operation,
                idempotency_key,
                {"profile": profile.to_profile().model_dump(mode="json")},
            )
            connection.commit()
            return profile
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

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
        connection = self._connection_factory()
        cursor = connection.cursor()
        operation = "account.password.change"
        try:
            locked = self._lock_valid_mutation_session(
                cursor,
                principal_id=principal_id,
                current_token_hash=current_token_hash,
                request_id=request_id,
                lock_all_sessions=True,
            )
            if locked is None:
                connection.commit()
                raise _session_invalid()
            account, _, timestamp, sessions = locked
            replay = self._begin_account_idempotency(
                cursor,
                principal_id,
                operation,
                idempotency_key,
                request_fingerprint,
            )
            if replay is not None:
                profile = _account_profile_from_payload(
                    cast(Mapping[str, object], replay["profile"])
                )
                connection.commit()
                return profile, int(cast(Any, replay["other_sessions_revoked"]))
            current_revision = int(cast(Any, account["account_revision"]))
            if current_revision != expected_revision:
                raise _account_revision_conflict(current_revision)
            if not secrets.compare_digest(str(account["password_hash"]), expected_password_hash):
                raise _account_revision_conflict(current_revision)
            self._classify_password_change_peers(
                cursor,
                account=account,
                current_token_hash=current_token_hash,
                sessions=sessions,
                timestamp=timestamp,
                request_id=request_id,
            )
            next_credential_revision = int(cast(Any, account["credential_revision"])) + 1
            cursor.execute(
                f"""
                UPDATE access_control.accounts
                SET password_hash = %s,
                    credential_revision = %s,
                    account_revision = account_revision + 1,
                    password_changed_at = %s, updated_at = %s
                WHERE principal_id = %s::uuid AND account_revision = %s
                RETURNING {_ACCOUNT_PROFILE_COLUMNS}
                """,
                (
                    new_password_hash,
                    next_credential_revision,
                    timestamp,
                    timestamp,
                    principal_id,
                    expected_revision,
                ),
            )
            raw_profile = cursor.fetchone()
            if raw_profile is None:
                raise _account_revision_conflict(
                    self._current_account_revision(cursor, principal_id)
                )
            profile = _account_profile(cursor, raw_profile)
            cursor.execute(
                """
                UPDATE access_control.sessions
                SET credential_revision = %s
                WHERE principal_id = %s::uuid AND token_hash = %s
                  AND revoked_at IS NULL
                """,
                (next_credential_revision, principal_id, current_token_hash),
            )
            cursor.execute(
                """
                UPDATE access_control.sessions
                SET revoked_at = %s, revocation_reason = 'PASSWORD_CHANGED'
                WHERE principal_id = %s::uuid AND token_hash <> %s
                  AND credential_revision = %s
                  AND revoked_at IS NULL
                RETURNING session_id::text AS session_id
                """,
                (
                    timestamp,
                    principal_id,
                    current_token_hash,
                    next_credential_revision - 1,
                ),
            )
            revoked_session_ids = tuple(
                str(_row(cursor, raw)["session_id"]) for raw in cursor.fetchall()
            )
            other_sessions_revoked = len(revoked_session_ids)
            for revoked_session_id in revoked_session_ids:
                self._audit(
                    cursor,
                    scope_kind="PLATFORM",
                    project_id=None,
                    actor_id=principal_id,
                    action="auth.session.revoked",
                    resource_type="session",
                    resource_id=revoked_session_id,
                    request_id=request_id,
                    outcome="SUCCEEDED",
                    safe_details={"reason": "PASSWORD_CHANGED"},
                    occurred_at=timestamp,
                )
            self._audit(
                cursor,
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
            self._finish_account_idempotency(
                cursor,
                principal_id,
                operation,
                idempotency_key,
                {
                    "profile": profile.to_profile().model_dump(mode="json"),
                    "other_sessions_revoked": other_sessions_revoked,
                },
            )
            connection.commit()
            return profile, other_sessions_revoked
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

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
