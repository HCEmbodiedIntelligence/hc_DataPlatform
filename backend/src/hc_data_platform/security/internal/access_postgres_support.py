"""Shared row mappers, SQL projections, and transaction/audit base for PostgreSQL access."""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Any, cast
from uuid import UUID, uuid4

from hc_data_platform.core.errors import problem

from ..access_models import (
    AccessRequestStatus,
    AccountAccessRequest,
    AccountNotification,
    AccountNotificationKind,
    AccountNotificationResourceType,
    AccountProfile,
    AccountProfileRecord,
    AccountStatus,
    CapabilityRequest,
    MembershipRequest,
)
from ..access_repository import (
    _account_principal_required,
    _account_revision_conflict,
    _fingerprint,
    _last_platform_admin_conflict,
    _not_found,
    _transition_conflict,
)
from ..admin_accounts import (
    ManagedAccount,
    recovery_email_hint,
)
from ..audit import canonical_hash
from ..capabilities import PLATFORM_ADMIN_CAPABILITIES


def _row(cursor: Any, raw: object) -> dict[str, object]:
    if isinstance(raw, Mapping):
        return {str(key): value for key, value in raw.items()}
    if cursor.description is None:
        raise RuntimeError("database cursor did not describe its result")
    values = cast(Sequence[object], raw)
    return dict(zip((str(column[0]) for column in cursor.description), values, strict=True))


def _membership(cursor: Any, raw: object) -> MembershipRequest:
    return MembershipRequest.model_validate(_row(cursor, raw))


def _capability(cursor: Any, raw: object) -> CapabilityRequest:
    values = _row(cursor, raw)
    values["capability_keys"] = tuple(cast(Sequence[str], values["capability_keys"]))
    return CapabilityRequest.model_validate(values)


_MEMBERSHIP_COLUMNS = """
request_id::text AS request_id, organization_id, project_id, requester_id::text AS requester_id,
status, reason, decided_by, decision_reason, created_at, updated_at, revision
""".strip()

_CAPABILITY_COLUMNS = """
request_id::text AS request_id, organization_id, project_id, requester_id::text AS requester_id,
capability_keys, expires_at, resource_id, replaces_request_id::text, status, reason, decided_by, decision_reason,
created_at, updated_at, revision
""".strip()

_ORGANIZATION_REQUEST_COLUMNS = """
request_id::text AS request_id, 'ORGANIZATION' AS kind, organization_id,
NULL::text AS project_id, ARRAY[]::text[] AS capability_keys, status, reason,
created_at, updated_at, revision
""".strip()

_ACCOUNT_PROFILE_COLUMNS = """
principal_id::text AS principal_id, display_username AS username, display_name,
status, created_at, updated_at, password_changed_at, account_revision AS revision
""".strip()

_MANAGED_ACCOUNT_COLUMNS = """
account.principal_id::text AS principal_id,
account.display_username AS username,
account.display_name,
CASE
    WHEN account.deleted_at IS NOT NULL THEN 'DELETED'
    ELSE account.status
END AS state,
CASE
    WHEN EXISTS (
        SELECT 1
        FROM access_control.platform_capability_grants platform_grant
        WHERE platform_grant.principal_id = account.principal_id
          AND platform_grant.capability_key = 'platform.admin'
          AND platform_grant.active
    ) THEN 'PLATFORM_ADMIN'
    ELSE 'USER'
END AS platform_role,
account.recovery_email,
(
    SELECT count(*)
    FROM access_control.sessions active_session
    WHERE active_session.principal_id = account.principal_id
      AND active_session.revoked_at IS NULL
) AS active_session_count,
account.created_at,
account.updated_at,
account.password_changed_at,
account.deleted_at,
account.account_revision AS revision
""".strip()

_NOTIFICATION_COLUMNS = """
notification_id::text AS notification_id, kind, organization_id, project_id,
resource_type, resource_id, state, created_at, read_at
""".strip()


def _account_profile(cursor: Any, raw: object) -> AccountProfileRecord:
    values = _row(cursor, raw)
    return AccountProfileRecord(
        principal_id=str(values["principal_id"]),
        username=str(values["username"]),
        display_name=str(values["display_name"]),
        status=AccountStatus(str(values["status"])),
        created_at=cast(datetime, values["created_at"]),
        updated_at=cast(datetime, values["updated_at"]),
        password_changed_at=cast(datetime, values["password_changed_at"]),
        revision=int(cast(Any, values["revision"])),
    )


def _organization_request(cursor: Any, raw: object) -> AccountAccessRequest:
    values = _row(cursor, raw)
    values["capability_keys"] = tuple(cast(Sequence[str], values["capability_keys"]))
    return AccountAccessRequest.model_validate(values)


def _notification(cursor: Any, raw: object) -> AccountNotification:
    return AccountNotification.model_validate(_row(cursor, raw))


def _account_profile_from_payload(payload: Mapping[str, object]) -> AccountProfileRecord:
    profile = AccountProfile.model_validate(payload)
    return AccountProfileRecord(
        principal_id=profile.principal_id,
        username=profile.username,
        display_name=profile.display_name,
        status=profile.status,
        created_at=profile.created_at,
        updated_at=profile.updated_at,
        password_changed_at=profile.password_changed_at,
        revision=profile.revision,
    )


def _managed_account(cursor: Any, raw: object) -> ManagedAccount:
    values = _row(cursor, raw)
    recovery_email = cast(str | None, values.pop("recovery_email", None))
    revision = int(cast(Any, values["revision"]))
    values["recovery_email_configured"] = recovery_email is not None
    values["recovery_email_hint"] = recovery_email_hint(recovery_email)
    values["etag"] = f'"v{revision}"'
    return ManagedAccount.model_validate(values)


def _principal_uuid(value: str) -> str | None:
    try:
        return str(UUID(value))
    except ValueError:
        return None


def _foreign_key_constraint_name(exc: BaseException) -> str | None:
    if getattr(exc, "sqlstate", None) != "23503":
        return None
    diagnostic = getattr(exc, "diag", None)
    constraint_name = getattr(diagnostic, "constraint_name", None)
    return constraint_name if isinstance(constraint_name, str) else None


def _organization_project_not_found() -> Exception:
    return problem(
        status=404,
        code="PROJECT_NOT_FOUND",
        title="Project not found",
        detail="The requested project does not exist in the specified organization.",
    )


def _require_active_organization(cursor: Any, principal: str, organization: str) -> None:
    from ..access_repository import _organization_membership_required

    cursor.execute("""
        SELECT 1 FROM access_control.organization_memberships
        WHERE principal_id=%s::uuid AND organization_id=%s AND active FOR SHARE
    """, (principal, organization))
    if cursor.fetchone() is None:
        cursor.execute("SELECT 1 FROM access_control.accounts WHERE principal_id=%s::uuid",(principal,))
        if cursor.fetchone() is None:
            raise _account_principal_required()
        raise _organization_membership_required()



class _PostgresAccessBase:
    _connection_factory: Callable[[], Any]

    @contextmanager
    def _db(self) -> Iterator[tuple[Any, Any]]:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            yield connection, cursor
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    @staticmethod
    def _get_managed_account(
        cursor: Any, principal_id: str, *, lock: bool = False
    ) -> ManagedAccount:
        cursor.execute(
            f"""
            SELECT {_MANAGED_ACCOUNT_COLUMNS}
            FROM access_control.accounts account
            WHERE account.principal_id = %s::uuid AND account.deleted_at IS NULL
            {"FOR UPDATE OF account" if lock else ""}
            """,
            (principal_id,),
        )
        raw = cursor.fetchone()
        if raw is None:
            raise _not_found("account")
        return _managed_account(cursor, raw)

    @staticmethod
    def _require_managed_mutation(account: ManagedAccount, expected_revision: int) -> None:
        if account.revision != expected_revision:
            raise _account_revision_conflict(account.revision)

    @staticmethod
    def _set_platform_admin_grants(
        cursor: Any,
        *,
        principal_id: str,
        actor_id: str,
        enabled: bool,
    ) -> None:
        if enabled:
            for capability in sorted(PLATFORM_ADMIN_CAPABILITIES):
                cursor.execute(
                    """
                    INSERT INTO access_control.platform_capability_grants (
                        principal_id, capability_key, active, granted_by,
                        granted_at, revoked_at, revoked_by
                    ) VALUES (%s::uuid, %s, true, %s, now(), NULL, NULL)
                    ON CONFLICT (principal_id, capability_key) DO UPDATE
                    SET active = true, granted_by = EXCLUDED.granted_by,
                        granted_at = now(), revoked_at = NULL, revoked_by = NULL
                    """,
                    (principal_id, capability, actor_id),
                )
            return
        cursor.execute(
            """
            UPDATE access_control.platform_capability_grants
            SET active = false, revoked_at = now(), revoked_by = %s
            WHERE principal_id = %s::uuid AND active
            """,
            (actor_id, principal_id),
        )

    @staticmethod
    def _require_another_active_platform_admin(cursor: Any, principal_id: str) -> None:
        cursor.execute(
            """
            SELECT count(DISTINCT account.principal_id) AS total
            FROM access_control.accounts account
            JOIN access_control.platform_capability_grants platform_grant
              ON platform_grant.principal_id = account.principal_id
             AND platform_grant.capability_key = 'platform.admin'
             AND platform_grant.active
            WHERE account.principal_id <> %s::uuid
              AND account.status = 'ACTIVE'
              AND account.deleted_at IS NULL
            """,
            (principal_id,),
        )
        raw = cursor.fetchone()
        total = 0 if raw is None else int(cast(Any, _row(cursor, raw)["total"]))
        if total < 1:
            raise _last_platform_admin_conflict()

    @staticmethod
    def _lock_platform_admin_set(cursor: Any) -> None:
        """Serialize removals from the active-admin set before last-admin checks."""

        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            ("hc-data-platform:platform-admin-set",),
        )

    @staticmethod
    def _revoke_account_sessions(cursor: Any, principal_id: str) -> int:
        cursor.execute(
            """
            UPDATE access_control.sessions
            SET revoked_at = now(), revocation_reason = 'ADMIN_REVOKED'
            WHERE principal_id = %s::uuid AND revoked_at IS NULL
            RETURNING session_id
            """,
            (principal_id,),
        )
        return len(cursor.fetchall())

    @staticmethod
    def _begin_idempotency(
        cursor: Any,
        actor_id: str,
        operation: str,
        idempotency_key: str,
        payload: Mapping[str, object],
    ) -> str | None:
        fingerprint = _fingerprint(payload)
        cursor.execute(
            """
            INSERT INTO access_control.command_idempotency (
                actor_id, operation, idempotency_key, request_fingerprint
            ) VALUES (%s, %s, %s, %s)
            ON CONFLICT (actor_id, operation, idempotency_key) DO NOTHING
            """,
            (actor_id, operation, idempotency_key, fingerprint),
        )
        cursor.execute(
            """
            SELECT request_fingerprint, resource_id::text AS resource_id
            FROM access_control.command_idempotency
            WHERE actor_id = %s AND operation = %s AND idempotency_key = %s
            FOR UPDATE
            """,
            (actor_id, operation, idempotency_key),
        )
        raw = cursor.fetchone()
        if raw is None:
            raise RuntimeError("PostgreSQL did not retain the idempotency row")
        values = _row(cursor, raw)
        if str(values["request_fingerprint"]) != fingerprint:
            raise problem(
                status=409,
                code="IDEMPOTENCY_KEY_REUSED",
                title="Idempotency key reused",
                detail="The idempotency key was already used with a different request.",
            )
        resource_id = values["resource_id"]
        return None if resource_id is None else str(resource_id)

    @staticmethod
    def _begin_account_idempotency(
        cursor: Any,
        principal_id: str,
        operation: str,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> Mapping[str, object] | None:
        cursor.execute(
            """
            INSERT INTO access_control.command_idempotency (
                actor_id, operation, idempotency_key, request_fingerprint
            ) VALUES (%s, %s, %s, %s)
            ON CONFLICT (actor_id, operation, idempotency_key) DO NOTHING
            """,
            (principal_id, operation, idempotency_key, request_fingerprint),
        )
        cursor.execute(
            """
            SELECT request_fingerprint, result_payload
            FROM access_control.command_idempotency
            WHERE actor_id = %s AND operation = %s AND idempotency_key = %s
            FOR UPDATE
            """,
            (principal_id, operation, idempotency_key),
        )
        raw = cursor.fetchone()
        if raw is None:
            raise RuntimeError("PostgreSQL did not retain the account idempotency row")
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
            return None
        if isinstance(payload, str):
            decoded = json.loads(payload)
            if not isinstance(decoded, dict):
                raise RuntimeError("account idempotency result is not an object")
            return cast(Mapping[str, object], decoded)
        return cast(Mapping[str, object], payload)

    @staticmethod
    def _finish_account_idempotency(
        cursor: Any,
        principal_id: str,
        operation: str,
        idempotency_key: str,
        result: Mapping[str, object],
    ) -> None:
        cursor.execute(
            """
            UPDATE access_control.command_idempotency
            SET resource_id = %s::uuid, result_payload = %s::jsonb
            WHERE actor_id = %s AND operation = %s AND idempotency_key = %s
            """,
            (
                principal_id,
                json.dumps(dict(result), ensure_ascii=False, sort_keys=True),
                principal_id,
                operation,
                idempotency_key,
            ),
        )

    @staticmethod
    def _current_account_revision(cursor: Any, principal_id: str) -> int:
        cursor.execute(
            """
            SELECT account_revision
            FROM access_control.accounts
            WHERE principal_id = %s::uuid
            """,
            (principal_id,),
        )
        raw = cursor.fetchone()
        if raw is None:
            raise _not_found("account")
        return int(cast(Any, _row(cursor, raw)["account_revision"]))

    @staticmethod
    def _finish_idempotency(
        cursor: Any, actor_id: str, operation: str, idempotency_key: str, resource_id: str
    ) -> None:
        cursor.execute(
            """
            UPDATE access_control.command_idempotency
            SET resource_id = %s::uuid
            WHERE actor_id = %s AND operation = %s AND idempotency_key = %s
            """,
            (resource_id, actor_id, operation, idempotency_key),
        )

    @staticmethod
    def _bump_revision(cursor: Any, principal_id: str) -> None:
        cursor.execute(
            """
            UPDATE access_control.accounts
            SET capability_revision = capability_revision + 1
            WHERE principal_id = %s::uuid
            """,
            (principal_id,),
        )

    @staticmethod
    def _insert_notification(
        cursor: Any,
        *,
        recipient_id: str,
        organization_id: str,
        project_id: str,
        resource_type: AccountNotificationResourceType,
        resource_id: str,
        event_key: str,
        kind: AccountNotificationKind,
    ) -> None:
        cursor.execute("SELECT set_config('app.subject_id', %s, true)", (recipient_id,))
        cursor.execute(
            """
            INSERT INTO access_control.account_notifications (
                notification_id, recipient_id, kind, organization_id, project_id,
                access_request_id, resource_type, resource_id, event_key, state
            ) VALUES (%s::uuid, %s::uuid, %s, %s, %s, %s::uuid, %s, %s, %s, 'UNREAD')
            ON CONFLICT (recipient_id, event_key) DO NOTHING
            """,
            (
                str(uuid4()),
                recipient_id,
                kind.value,
                organization_id,
                project_id,
                resource_id,
                resource_type.value,
                resource_id,
                event_key,
            ),
        )

    @staticmethod
    def _audit(
        cursor: Any,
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
        safe_details: Mapping[str, object] | None = None,
        occurred_at: datetime | None = None,
    ) -> None:
        event_id = str(uuid4())
        safe_payload = {
            "scope_kind": scope_kind,
            "outcome": outcome,
            **dict(safe_details or {}),
        }
        cursor.execute(
            """
            INSERT INTO access_control.audit_events (
                event_id, scope_kind, organization_id, project_id, actor_id, action,
                resource_type, resource_id, request_id, outcome, safe_details,
                occurred_at
            ) VALUES (
                %s::uuid, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb,
                COALESCE(%s, now())
            )
            """,
            (
                event_id,
                scope_kind,
                organization_id,
                project_id,
                actor_id,
                action,
                resource_type,
                resource_id,
                request_id,
                outcome,
                json.dumps(dict(safe_details or {}), ensure_ascii=False, sort_keys=True),
                occurred_at,
            ),
        )
        if project_id is None:
            return
        # P20 keeps its compatibility audit API, while project-scoped facts also
        # enter the single cross-domain core audit stream in the same transaction.
        cursor.execute(
            "SELECT set_config('app.organization_id', %s, true)",
            (organization_id or "",),
        )
        cursor.execute(
            "SELECT set_config('app.project_id', %s, true)",
            (project_id,),
        )
        cursor.execute(
            """
            INSERT INTO core.audit_events (
                audit_id, project_id, region_code, actor_id, action,
                resource_type, resource_id, request_id, before_hash,
                after_hash, details, occurred_at
            ) VALUES (
                %s::uuid, %s, NULL, %s, %s, %s, %s, %s,
                NULL, %s, %s::jsonb, now()
            ) ON CONFLICT (audit_id) DO NOTHING
            """,
            (
                event_id,
                project_id,
                actor_id or "anonymous-subject",
                action,
                resource_type,
                resource_id,
                request_id,
                canonical_hash(safe_payload),
                json.dumps(safe_payload, ensure_ascii=False, sort_keys=True),
            ),
        )

    _REQUEST_SPECS: dict[str, tuple[str, str, Any]] = {
        "membership_request": (
            "access_control.membership_requests",
            _MEMBERSHIP_COLUMNS,
            _membership,
        ),
        "capability_request": (
            "access_control.capability_requests",
            _CAPABILITY_COLUMNS,
            _capability,
        ),
    }

    @classmethod
    def _get_project_request(
        cls,
        cursor: Any,
        kind: str,
        organization_id: str,
        project_id: str,
        access_request_id: str,
        *,
        lock: bool = False,
    ) -> Any:
        table, columns, parser = cls._REQUEST_SPECS[kind]
        cursor.execute(
            f"""
            SELECT {columns}
            FROM {table}
            WHERE request_id = %s::uuid AND organization_id = %s AND project_id = %s
            {"FOR UPDATE" if lock else ""}
            """,
            (access_request_id, organization_id, project_id),
        )
        raw = cursor.fetchone()
        if raw is None:
            raise _not_found(kind)
        return parser(cursor, raw)

    @classmethod
    def _update_project_request_status(
        cls,
        cursor: Any,
        kind: str,
        item: Any,
        target_status: AccessRequestStatus,
        *,
        actor_id: str | None,
        reason: str | None,
    ) -> Any:
        table, columns, parser = cls._REQUEST_SPECS[kind]
        cursor.execute(
            f"""
            UPDATE {table}
            SET status = %s, decided_by = %s, decision_reason = %s,
                updated_at = now(), revision = revision + 1
            WHERE request_id = %s::uuid AND revision = %s
            RETURNING {columns}
            """,
            (target_status.value, actor_id, reason, item.request_id, item.revision),
        )
        raw = cursor.fetchone()
        if raw is None:
            raise _transition_conflict(item.status)
        return parser(cursor, raw)

    def _audit_project_request(
        self, cursor: Any, kind: str, item: Any, actor_id: str, action: str, request_id: str
    ) -> None:
        details: dict[str, object] = {
            "status": item.status.value,
            "requester_id": item.requester_id,
        }
        if kind == "capability_request":
            details["capability_keys"] = list(item.capability_keys)
        self._audit(
            cursor,
            scope_kind="PROJECT",
            organization_id=item.organization_id,
            project_id=item.project_id,
            actor_id=actor_id,
            action=action,
            resource_type=kind,
            resource_id=item.request_id,
            request_id=request_id,
            outcome="SUCCEEDED",
            safe_details=details,
        )
