"""PostgreSQL account registration, credential lookup, and profile repository methods."""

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
from .access_postgres_support import (
    _ACCOUNT_PROFILE_COLUMNS,
    _account_profile,
    _account_profile_from_payload,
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
