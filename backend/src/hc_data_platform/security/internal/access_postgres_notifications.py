"""PostgreSQL scope-region, session-listing, revocation, and notification methods."""

from __future__ import annotations

from datetime import datetime

from ..access_models import (
    AccountNotification,
    AccountNotificationState,
    AvailableScope,
    OwnSession,
)
from ..access_repository import (
    _current_session_protected,
    _not_found,
    _session_invalid,
)
from .access_postgres_support import (
    _NOTIFICATION_COLUMNS,
    _notification,
    _PostgresAccessBase,
    _principal_uuid,
    _row,
)


class _PostgresNotificationsMixin(_PostgresAccessBase):
    def available_scope_regions(self, scope: AvailableScope) -> tuple[str, ...]:
        """Find business regions for an already authorized project at bootstrap only.

        These are navigation choices, not new grants or S3 bucket regions. The
        directory read spans regions but is always limited to this exact tenant
        and project; restricted grants retain their explicit region allowlist.
        """
        if not scope.project_wide:
            return scope.region_codes
        with self._connection_factory() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT set_config('app.platform_admin', 'true', true)")
            cursor.execute(
                """WITH selected_scope(organization_id, project_id) AS (VALUES (%s, %s)),
                regions AS (
                    SELECT d.region_code, 0 AS priority FROM dataset_registry.datasets d
                    JOIN selected_scope s USING (organization_id, project_id)
                    UNION ALL
                    SELECT d.region_code, 1 FROM ingest.data_sources d
                    JOIN selected_scope s USING (organization_id, project_id)
                    UNION ALL
                    SELECT d.region_code, 2 FROM ingest.collection_jobs d
                    JOIN selected_scope s USING (organization_id, project_id)
                    UNION ALL
                    SELECT d.upload_region_code, 3 FROM collection_tasks.collection_tasks d
                    JOIN selected_scope s USING (organization_id, project_id)
                )
                SELECT region_code FROM regions WHERE region_code <> ''
                GROUP BY region_code ORDER BY min(priority), region_code""",
                (scope.organization_id, scope.project_id),
            )
            regions = tuple(str(_row(cursor, row)["region_code"]) for row in cursor.fetchall())
        return regions or ("global",)

    def list_own_sessions(
        self, *, principal_id: str, current_session_id: str
    ) -> tuple[OwnSession, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT s.session_id::text AS session_id, s.issued_at, s.last_seen_at,
                       s.session_id = %s::uuid AS current
                FROM access_control.sessions s
                JOIN access_control.accounts a USING (principal_id)
                WHERE s.principal_id = %s::uuid AND a.status = 'ACTIVE'
                  AND s.credential_revision = a.credential_revision AND s.revoked_at IS NULL
                  AND s.last_seen_at > statement_timestamp() - make_interval(secs => %s)
                  AND s.issued_at > statement_timestamp() - make_interval(secs => %s)
                ORDER BY s.issued_at DESC, s.session_id DESC
                """,
                (
                    current_session_id,
                    principal_id,
                    self._session_idle_ttl_seconds,
                    self._session_absolute_ttl_seconds,
                ),
            )
            items = tuple(OwnSession.model_validate(_row(cursor, row)) for row in cursor.fetchall())
            if not any(item.current for item in items):
                raise _session_invalid()
            return items

    def revoke_other_session(
        self, *, principal_id: str, current_token_hash: str, target_id: str, request_id: str
    ) -> None:
        with self._db() as (connection, cursor):
            # Account-first locking also serializes opposite-device requests and password changes.
            locked = self._lock_valid_mutation_session(
                cursor,
                principal_id=principal_id,
                current_token_hash=current_token_hash,
                request_id=request_id,
            )
            if locked is None:
                connection.commit()
                raise _session_invalid()
            account, current, _, _ = locked
            if current["session_id"] == target_id:
                raise _current_session_protected()
            cursor.execute(
                """
                SELECT session_id::text AS session_id, principal_id::text AS principal_id,
                       issued_at, last_seen_at, revoked_at
                FROM access_control.sessions
                WHERE principal_id = %s::uuid AND session_id = %s::uuid
                  AND credential_revision = %s AND revoked_at IS NULL
                FOR UPDATE
                """,
                (principal_id, target_id, account["credential_revision"]),
            )
            row = cursor.fetchone()
            peer = _row(cursor, row) if row is not None else None
            # A concurrent logout can hold the peer lock beyond the caller's idle TTL.
            timestamp = self._database_timestamp(cursor)
            if self._session_expired_at(current, timestamp):
                self._mark_locked_session_invalid(
                    cursor,
                    current,
                    reason="EXPIRED",
                    timestamp=timestamp,
                    request_id=request_id,
                )
                connection.commit()
                raise _session_invalid()
            if peer is not None and not self._session_expired_at(peer, timestamp):
                self._mark_locked_session_invalid(
                    cursor,
                    peer,
                    reason="LOGOUT",
                    audit_context={
                        "source": "OWNER_REVOKED",
                        "initiating_session_id": str(current["session_id"]),
                    },
                    timestamp=timestamp,
                    request_id=request_id,
                )
            connection.commit()

    def revoke_session(self, *, token_hash: str, request_id: str) -> None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT session_id::text AS session_id, principal_id::text AS principal_id,
                       revoked_at
                FROM access_control.sessions
                WHERE token_hash = %s
                FOR UPDATE
                """,
                (token_hash,),
            )
            raw = cursor.fetchone()
            if raw is not None:
                values = _row(cursor, raw)
                if values["revoked_at"] is None:
                    timestamp = self._database_timestamp(cursor)
                    cursor.execute(
                        """
                        UPDATE access_control.sessions
                        SET revoked_at = %s, revocation_reason = 'LOGOUT'
                        WHERE session_id = %s::uuid AND revoked_at IS NULL
                        """,
                        (timestamp, str(values["session_id"])),
                    )
                    self._audit(
                        cursor,
                        scope_kind="PLATFORM",
                        project_id=None,
                        actor_id=str(values["principal_id"]),
                        action="auth.session.revoked",
                        resource_type="session",
                        resource_id=str(values["session_id"]),
                        request_id=request_id,
                        outcome="SUCCEEDED",
                        safe_details={"reason": "LOGOUT"},
                        occurred_at=timestamp,
                    )
            connection.commit()

    def record_failed_login(self, *, principal_id: str | None, request_id: str) -> None:
        with self._db() as (connection, cursor):
            self._audit(
                cursor,
                scope_kind="PLATFORM",
                project_id=None,
                actor_id=principal_id,
                action="auth.login.failed",
                resource_type="account",
                resource_id=principal_id or "anonymous-subject",
                request_id=request_id,
                outcome="DENIED",
            )
            connection.commit()

    def count_unread_notifications(self, *, principal_id: str) -> int:
        account_id = _principal_uuid(principal_id)
        if account_id is None:
            return 0
        with self._db() as (_, cursor):
            cursor.execute("SELECT set_config('app.subject_id', %s, true)", (account_id,))
            cursor.execute(
                """
                SELECT count(*)
                  FROM access_control.account_notifications
                 WHERE recipient_id = %s::uuid AND state = 'UNREAD'
                """,
                (account_id,),
            )
            raw = cursor.fetchone()
            return 0 if raw is None else int(raw[0])

    def list_notifications(
        self,
        *,
        principal_id: str,
        state: AccountNotificationState | None,
        before: tuple[datetime, str] | None,
        limit: int,
    ) -> tuple[AccountNotification, ...]:
        account_id = _principal_uuid(principal_id)
        if account_id is None:
            return ()
        clauses = ["recipient_id = %s::uuid"]
        params: list[object] = [account_id]
        if state is not None:
            clauses.append("state = %s")
            params.append(state.value)
        if before is not None:
            clauses.append("(created_at, notification_id::text) < (%s, %s)")
            params.extend(before)
        with self._db() as (_, cursor):
            cursor.execute("SELECT set_config('app.subject_id', %s, true)", (account_id,))
            cursor.execute(
                f"""
                SELECT {_NOTIFICATION_COLUMNS}
                  FROM access_control.account_notifications
                 WHERE {" AND ".join(clauses)}
                 ORDER BY created_at DESC, notification_id DESC
                 LIMIT %s
                """,
                (*params, limit),
            )
            return tuple(_notification(cursor, raw) for raw in cursor.fetchall())

    def mark_notification_read(
        self, *, principal_id: str, notification_id: str, request_id: str
    ) -> bool:
        account_id = _principal_uuid(principal_id)
        if account_id is None:
            raise _not_found("notification")
        with self._db() as (connection, cursor):
            cursor.execute("SELECT set_config('app.subject_id', %s, true)", (account_id,))
            timestamp = self._database_timestamp(cursor)
            cursor.execute(
                f"""
                UPDATE access_control.account_notifications
                   SET state = 'READ', read_at = %s
                 WHERE notification_id = %s::uuid
                   AND recipient_id = %s::uuid
                   AND state = 'UNREAD'
                RETURNING {_NOTIFICATION_COLUMNS}
                """,
                (timestamp, notification_id, account_id),
            )
            raw = cursor.fetchone()
            if raw is not None:
                notification = _notification(cursor, raw)
                self._audit(
                    cursor,
                    scope_kind="PLATFORM",
                    project_id=None,
                    actor_id=account_id,
                    action="account.notification.read",
                    resource_type="account_notification",
                    resource_id=notification.notification_id,
                    request_id=request_id,
                    outcome="SUCCEEDED",
                    safe_details={"kind": notification.kind.value},
                    occurred_at=timestamp,
                )
                connection.commit()
                return True
            cursor.execute(
                """
                SELECT 1
                  FROM access_control.account_notifications
                 WHERE notification_id = %s::uuid AND recipient_id = %s::uuid
                """,
                (notification_id, account_id),
            )
            if cursor.fetchone() is None:
                raise _not_found("notification")
            connection.commit()
            return False
