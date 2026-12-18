"""PostgreSQL session lifecycle and notification repository methods."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import uuid4

from ..access_models import (
    AccountNotification,
    AccountNotificationState,
    AccountPrincipal,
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
    _session_invalid,
)
from ..capabilities import CAPABILITY_PLATFORM_ADMIN, ORGANIZATION_ADMIN_PROJECT_CAPABILITIES
from .access_postgres_support import (
    _NOTIFICATION_COLUMNS,
    _notification,
    _PostgresAccessBase,
    _principal_uuid,
    _row,
)


class _PostgresSessionsMixin(_PostgresAccessBase):
    @staticmethod
    def _database_timestamp(cursor: Any) -> datetime:
        cursor.execute("SELECT clock_timestamp() AS checked_at")
        raw = cursor.fetchone()
        if raw is None:
            raise RuntimeError("PostgreSQL did not return a lifecycle timestamp")
        return cast(datetime, _row(cursor, raw)["checked_at"])

    def _session_invalid_reason(
        self,
        row: Mapping[str, object],
        *,
        timestamp: datetime,
        session_revision_key: str = "credential_revision",
        account_revision_key: str = "account_credential_revision",
    ) -> str | None:
        if self._session_expired_at(row, timestamp):
            return "EXPIRED"
        if str(row["status"]) != AccountStatus.ACTIVE.value:
            return "ACCOUNT_DISABLED"
        if int(cast(Any, row[session_revision_key])) != int(cast(Any, row[account_revision_key])):
            return "PASSWORD_CHANGED"
        return None

    def _session_expired_at(
        self,
        session: Mapping[str, object],
        timestamp: datetime,
    ) -> bool:
        return timestamp >= cast(datetime, session["last_seen_at"]) + timedelta(
            seconds=self._session_idle_ttl_seconds
        ) or timestamp >= cast(datetime, session["issued_at"]) + timedelta(
            seconds=self._session_absolute_ttl_seconds
        )

    def _mark_locked_session_invalid(
        self,
        cursor: Any,
        session: dict[str, object],
        *,
        reason: str,
        timestamp: datetime,
        request_id: str,
        audit_context: Mapping[str, str] | None = None,
    ) -> bool:
        if session["revoked_at"] is not None:
            return False
        cursor.execute(
            """
            UPDATE access_control.sessions
            SET revoked_at = %s, revocation_reason = %s
            WHERE session_id = %s::uuid AND revoked_at IS NULL
            RETURNING session_id::text AS session_id
            """,
            (timestamp, reason, str(session["session_id"])),
        )
        if cursor.fetchone() is None:
            return False
        session["revoked_at"] = timestamp
        session["revocation_reason"] = reason
        self._audit(
            cursor,
            scope_kind="PLATFORM",
            project_id=None,
            actor_id=str(session["principal_id"]),
            action="auth.session.expired" if reason == "EXPIRED" else "auth.session.revoked",
            resource_type="session",
            resource_id=str(session["session_id"]),
            request_id=request_id,
            outcome="SUCCEEDED",
            safe_details={**(audit_context or {}), "reason": reason},
            occurred_at=timestamp,
        )
        return True

    def _lock_valid_mutation_session(
        self,
        cursor: Any,
        *,
        principal_id: str,
        current_token_hash: str,
        request_id: str,
        lock_all_sessions: bool = False,
    ) -> (
        tuple[
            dict[str, object],
            dict[str, object],
            datetime,
            tuple[dict[str, object], ...],
        ]
        | None
    ):
        cursor.execute(
            """
            SELECT password_hash, account_revision, credential_revision, status
            FROM access_control.accounts
            WHERE principal_id = %s::uuid
            FOR UPDATE
            """,
            (principal_id,),
        )
        raw_account = cursor.fetchone()
        if raw_account is None:
            return None
        account = _row(cursor, raw_account)
        if lock_all_sessions:
            cursor.execute(
                """
                SELECT session_id::text AS session_id,
                       principal_id::text AS principal_id,
                       token_hash, credential_revision, issued_at, last_seen_at,
                       revoked_at, revocation_reason
                FROM access_control.sessions
                WHERE principal_id = %s::uuid
                  AND (revoked_at IS NULL OR token_hash = %s)
                ORDER BY session_id
                FOR UPDATE
                """,
                (principal_id, current_token_hash),
            )
        else:
            cursor.execute(
                """
                SELECT session_id::text AS session_id,
                       principal_id::text AS principal_id,
                       token_hash, credential_revision, issued_at, last_seen_at,
                       revoked_at, revocation_reason
                FROM access_control.sessions
                WHERE principal_id = %s::uuid AND token_hash = %s
                FOR UPDATE
                """,
                (principal_id, current_token_hash),
            )
        sessions = tuple(_row(cursor, raw) for raw in cursor.fetchall())
        timestamp = self._database_timestamp(cursor)
        current = next(
            (session for session in sessions if str(session["token_hash"]) == current_token_hash),
            None,
        )
        if current is None or current["revoked_at"] is not None:
            return None

        if self._session_expired_at(current, timestamp):
            self._mark_locked_session_invalid(
                cursor,
                current,
                reason="EXPIRED",
                timestamp=timestamp,
                request_id=request_id,
            )

        if str(account["status"]) != AccountStatus.ACTIVE.value:
            self._mark_locked_session_invalid(
                cursor,
                current,
                reason="ACCOUNT_DISABLED",
                timestamp=timestamp,
                request_id=request_id,
            )
        elif int(cast(Any, current["credential_revision"])) != int(
            cast(Any, account["credential_revision"])
        ):
            self._mark_locked_session_invalid(
                cursor,
                current,
                reason="PASSWORD_CHANGED",
                timestamp=timestamp,
                request_id=request_id,
            )

        if current["revoked_at"] is not None:
            return None
        return account, current, timestamp, sessions

    def _classify_password_change_peers(
        self,
        cursor: Any,
        *,
        account: dict[str, object],
        current_token_hash: str,
        sessions: tuple[dict[str, object], ...],
        timestamp: datetime,
        request_id: str,
    ) -> None:
        credential_revision = int(cast(Any, account["credential_revision"]))
        for session in sessions:
            if (
                str(session["token_hash"]) == current_token_hash
                or session["revoked_at"] is not None
            ):
                continue
            if self._session_expired_at(session, timestamp):
                self._mark_locked_session_invalid(
                    cursor,
                    session,
                    reason="EXPIRED",
                    timestamp=timestamp,
                    request_id=request_id,
                )
            elif int(cast(Any, session["credential_revision"])) != credential_revision:
                self._mark_locked_session_invalid(
                    cursor,
                    session,
                    reason="PASSWORD_CHANGED",
                    timestamp=timestamp,
                    request_id=request_id,
                )

    def create_session(
        self,
        *,
        principal_id: str,
        token_hash: str,
        expected_password_hash: str,
        expected_credential_revision: int,
        request_id: str,
    ) -> SessionIssueResult:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT credential_revision
                FROM access_control.accounts
                WHERE principal_id = %s::uuid
                  AND status = 'ACTIVE'
                  AND password_hash = %s
                  AND credential_revision = %s
                FOR UPDATE
                """,
                (
                    principal_id,
                    expected_password_hash,
                    expected_credential_revision,
                ),
            )
            raw_account = cursor.fetchone()
            if raw_account is None:
                return SessionIssueStaleCredentials()
            credential_revision = int(cast(Any, _row(cursor, raw_account)["credential_revision"]))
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
            timestamp = self._database_timestamp(cursor)
            cursor.execute(
                """
                UPDATE access_control.sessions
                SET revoked_at = %s, revocation_reason = 'EXPIRED'
                WHERE principal_id = %s::uuid
                  AND revoked_at IS NULL
                  AND (
                    last_seen_at <= %s - make_interval(secs => %s)
                    OR issued_at <= %s - make_interval(secs => %s)
                  )
                RETURNING session_id::text AS session_id
                """,
                (
                    timestamp,
                    principal_id,
                    timestamp,
                    self._session_idle_ttl_seconds,
                    timestamp,
                    self._session_absolute_ttl_seconds,
                ),
            )
            expired_session_ids = tuple(
                str(_row(cursor, raw)["session_id"]) for raw in cursor.fetchall()
            )
            cursor.execute(
                """
                UPDATE access_control.sessions
                SET revoked_at = %s, revocation_reason = 'PASSWORD_CHANGED'
                WHERE principal_id = %s::uuid
                  AND credential_revision <> %s
                  AND revoked_at IS NULL
                RETURNING session_id::text AS session_id
                """,
                (timestamp, principal_id, credential_revision),
            )
            invalid_session_ids = tuple(
                str(_row(cursor, raw)["session_id"]) for raw in cursor.fetchall()
            )
            for expired_session_id in expired_session_ids:
                self._audit(
                    cursor,
                    scope_kind="PLATFORM",
                    project_id=None,
                    actor_id=principal_id,
                    action="auth.session.expired",
                    resource_type="session",
                    resource_id=expired_session_id,
                    request_id=request_id,
                    outcome="SUCCEEDED",
                    safe_details={"reason": "EXPIRED"},
                    occurred_at=timestamp,
                )
            for invalid_session_id in invalid_session_ids:
                self._audit(
                    cursor,
                    scope_kind="PLATFORM",
                    project_id=None,
                    actor_id=principal_id,
                    action="auth.session.revoked",
                    resource_type="session",
                    resource_id=invalid_session_id,
                    request_id=request_id,
                    outcome="SUCCEEDED",
                    safe_details={"reason": "PASSWORD_CHANGED"},
                    occurred_at=timestamp,
                )
            cursor.execute(
                """
                SELECT count(*) AS active_count,
                       min(
                           LEAST(
                               last_seen_at + make_interval(secs => %s),
                               issued_at + make_interval(secs => %s)
                           )
                       ) AS earliest_expires_at
                FROM access_control.sessions
                WHERE principal_id = %s::uuid
                  AND credential_revision = %s
                  AND revoked_at IS NULL
                """,
                (
                    self._session_idle_ttl_seconds,
                    self._session_absolute_ttl_seconds,
                    principal_id,
                    credential_revision,
                ),
            )
            capacity = _row(cursor, cursor.fetchone())
            active_count = int(cast(Any, capacity["active_count"]))
            if active_count >= self._max_active_sessions:
                earliest_expires_at = capacity["earliest_expires_at"]
                if not isinstance(earliest_expires_at, datetime):
                    raise RuntimeError("active sessions have no expiry timestamp")
                retry_after_seconds = _bounded_session_retry_after_seconds(
                    expires_at=earliest_expires_at,
                    timestamp=timestamp,
                )
                self._audit(
                    cursor,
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
                self._audit(
                    cursor,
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
                connection.commit()
                return SessionIssueCapacityRejected(retry_after_seconds=retry_after_seconds)

            session_id = str(uuid4())
            cursor.execute(
                """
                INSERT INTO access_control.sessions (
                    session_id, principal_id, token_hash, credential_revision,
                    issued_at, last_seen_at
                ) VALUES (%s::uuid, %s::uuid, %s, %s, %s, %s)
                """,
                (
                    session_id,
                    principal_id,
                    token_hash,
                    credential_revision,
                    timestamp,
                    timestamp,
                ),
            )
            self._audit(
                cursor,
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
            self._audit(
                cursor,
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
            connection.commit()
            return SessionIssued(session_id=session_id)

    def resolve_session(
        self,
        token_hash: str,
        *,
        request_id: str | None = None,
        allow_session_mutation: bool = True,
    ) -> ResolvedSession | None:
        connection = self._connection_factory()
        cursor = connection.cursor()
        audit_request_id = request_id or str(uuid4())
        try:
            cursor.execute(
                """
                SELECT s.session_id::text AS session_id,
                       s.principal_id::text AS principal_id,
                       s.token_hash,
                       s.credential_revision AS session_credential_revision,
                       s.issued_at,
                       s.last_seen_at,
                       s.revoked_at,
                       s.revocation_reason,
                       a.display_username AS username,
                       a.display_name,
                       a.status,
                       a.created_at,
                       a.capability_revision,
                       a.credential_revision AS account_credential_revision,
                       clock_timestamp() AS checked_at
                FROM access_control.sessions AS s
                JOIN access_control.accounts AS a
                  ON a.principal_id = s.principal_id
                WHERE s.token_hash = %s
                """,
                (token_hash,),
            )
            raw_session = cursor.fetchone()
            if raw_session is None:
                return None
            row = _row(cursor, raw_session)
            if row["revoked_at"] is not None:
                return None
            principal_id = str(row["principal_id"])
            session_id = str(row["session_id"])
            timestamp = cast(datetime, row["checked_at"])
            reason = self._session_invalid_reason(
                row,
                timestamp=timestamp,
                session_revision_key="session_credential_revision",
                account_revision_key="account_credential_revision",
            )
            if reason is not None:
                if allow_session_mutation:
                    cursor.execute(
                        """
                        SELECT s.session_id::text AS session_id,
                               s.principal_id::text AS principal_id,
                               s.credential_revision AS session_credential_revision,
                               s.issued_at,
                               s.last_seen_at,
                               s.revoked_at,
                               a.status,
                               a.credential_revision AS account_credential_revision,
                               clock_timestamp() AS checked_at
                        FROM access_control.accounts AS a
                        JOIN access_control.sessions AS s
                          ON s.principal_id = a.principal_id
                        WHERE a.principal_id = %s::uuid
                          AND s.session_id = %s::uuid
                        FOR SHARE OF a
                        FOR UPDATE OF s
                        """,
                        (principal_id, session_id),
                    )
                    raw_locked = cursor.fetchone()
                    if raw_locked is not None:
                        locked = _row(cursor, raw_locked)
                        locked_ts = cast(datetime, locked["checked_at"])
                        locked_reason = self._session_invalid_reason(
                            locked,
                            timestamp=locked_ts,
                            session_revision_key="session_credential_revision",
                            account_revision_key="account_credential_revision",
                        )
                        if locked["revoked_at"] is None and locked_reason is not None:
                            self._mark_locked_session_invalid(
                                cursor,
                                locked,
                                reason=locked_reason,
                                timestamp=locked_ts,
                                request_id=audit_request_id,
                            )
                            connection.commit()
                return None
            if allow_session_mutation and timestamp >= cast(
                datetime, row["last_seen_at"]
            ) + timedelta(seconds=self._session_touch_interval_seconds):
                touch_cutoff = timestamp - timedelta(
                    seconds=self._session_touch_interval_seconds
                )
                cursor.execute(
                    """
                    UPDATE access_control.sessions
                    SET last_seen_at = %s
                    WHERE session_id = (
                        SELECT session_id
                        FROM access_control.sessions
                        WHERE session_id = %s::uuid
                          AND revoked_at IS NULL
                          AND last_seen_at <= %s
                        FOR UPDATE SKIP LOCKED
                    )
                    """,
                    (timestamp, session_id, touch_cutoff),
                )
            cursor.execute(
                """
                SELECT capability_key
                FROM access_control.platform_capability_grants
                WHERE principal_id = %s::uuid AND active
                ORDER BY capability_key
                """,
                (principal_id,),
            )
            platform_capabilities = tuple(
                str(_row(cursor, item)["capability_key"]) for item in cursor.fetchall()
            )
            is_platform_admin = CAPABILITY_PLATFORM_ADMIN in platform_capabilities
            cursor.execute(
                """SELECT organization_id,is_administrator FROM access_control.organization_memberships
                   WHERE principal_id=%s::uuid AND active""",
                (principal_id,),
            )
            memberships = [_row(cursor, r) for r in cursor.fetchall()]
            organization_ids = frozenset(str(r["organization_id"]) for r in memberships)
            managed = [str(r["organization_id"]) for r in memberships if r["is_administrator"]]
            project_names: dict[tuple[str, str], str]
            leads: set[tuple[str, str]] = set()
            if is_platform_admin:
                cursor.execute("SELECT set_config('app.platform_admin', 'true', true)")
                cursor.execute(
                    """
                    SELECT project.organization_id,
                           COALESCE(organization.display_name, project.organization_id)
                               AS organization_name,
                           project.project_id,
                           project.display_name AS project_name,
                           ARRAY[]::text[] AS capability_keys
                    FROM access_control.active_projects project
                    LEFT JOIN access_control.organization_join_codes organization
                      ON organization.organization_id = project.organization_id
                    ORDER BY project.organization_id, project.project_id
                    """
                )
                raw_scopes = tuple(_row(cursor, item) for item in cursor.fetchall())
                project_names = {
                    (str(scope["organization_id"]), str(scope["project_id"])): str(
                        scope["project_name"]
                    )
                    for scope in raw_scopes
                }
            else:
                # registry.organization_projects enforces project RLS; read joined
                # authorized memberships under transaction-local admin scope and clear in finally.
                reset_admin = True
                cursor.execute("SELECT set_config('app.platform_admin', 'true', true)")
                try:
                    cursor.execute(
                        """
                        SELECT membership.organization_id,
                               COALESCE(organization.display_name, membership.organization_id)
                                   AS organization_name,
                               membership.project_id,
                               COALESCE(project.display_name, membership.project_id)
                                   AS project_name,
                               BOOL_OR(membership.is_administrator) AS is_project_admin,
                               membership.assigned_roles || membership.assigned_permissions || COALESCE(array_agg(DISTINCT capability_grant.capability_key)
                                   FILTER (WHERE capability_grant.capability_key IS NOT NULL),
                                   ARRAY[]::text[])
                                   AS capability_keys
                        FROM access_control.memberships membership
                        LEFT JOIN access_control.capability_grants capability_grant
                          ON capability_grant.principal_id = membership.principal_id
                         AND capability_grant.organization_id = membership.organization_id
                         AND capability_grant.project_id = membership.project_id
                         AND capability_grant.active
                         AND (capability_grant.expires_at IS NULL OR capability_grant.expires_at > now())
                        LEFT JOIN access_control.organization_join_codes organization
                          ON organization.organization_id = membership.organization_id
                        LEFT JOIN registry.organization_projects project
                          ON project.organization_id = membership.organization_id
                         AND project.project_id = membership.project_id
                        WHERE membership.principal_id = %s::uuid AND membership.active
                        GROUP BY membership.organization_id,
                                 organization.display_name,
                                 membership.project_id,
                                 project.display_name,
                                 membership.assigned_roles,
                                 membership.assigned_permissions
                        ORDER BY membership.organization_id, membership.project_id
                        """,
                        (principal_id,),
                    )
                    raw_scopes = tuple(_row(cursor, item) for item in cursor.fetchall())
                    project_names = {
                        (str(scope["organization_id"]), str(scope["project_id"])): str(
                            scope["project_name"]
                        )
                        for scope in raw_scopes
                    }
                    leads = {
                        (str(scope["organization_id"]), str(scope["project_id"]))
                        for scope in raw_scopes
                        if scope.get("is_project_admin")
                    }
                    scopes_by_key = {(r["organization_id"], r["project_id"]): r for r in raw_scopes}
                    if managed:
                        cursor.execute(
                            """SELECT p.organization_id,p.project_id,p.display_name AS project_name,
                               COALESCE(o.display_name,p.organization_id) AS organization_name FROM access_control.active_projects p
                               LEFT JOIN access_control.organization_join_codes o USING(organization_id)
                               WHERE p.organization_id=ANY(%s::text[])""",
                            (managed,),
                        )
                        for row_managed in (_row(cursor, r) for r in cursor.fetchall()):
                            key = (row_managed["organization_id"], row_managed["project_id"])
                            existing = scopes_by_key.setdefault(
                                key, dict(**row_managed, capability_keys=[])
                            )
                            existing["capability_keys"] = [
                                *existing["capability_keys"],
                                *ORGANIZATION_ADMIN_PROJECT_CAPABILITIES,
                            ]
                            project_names[key] = str(row_managed["project_name"])
                except BaseException:
                    reset_admin = False
                    raise
                finally:
                    if reset_admin:
                        cursor.execute("SELECT set_config('app.platform_admin', 'false', true)")
                for key in leads:
                    if key in scopes_by_key:
                        scope_row = scopes_by_key[key]
                        scope_row["capability_keys"] = [
                            *scope_row["capability_keys"],
                            "role.project_admin",
                        ]
                raw_scopes = tuple(scopes_by_key[k] for k in sorted(scopes_by_key))
            scopes = tuple(
                AvailableScope(
                    organization_id=str(scope["organization_id"]),
                    organization_name=str(scope["organization_name"]),
                    project_id=str(scope["project_id"]),
                    project_name=project_names[
                        (str(scope["organization_id"]), str(scope["project_id"]))
                    ],
                    region_codes=(),
                    project_wide=True,
                    capabilities=tuple(sorted(set(cast(Sequence[str], scope["capability_keys"])))),
                )
                for scope in raw_scopes
            )
            resolved = ResolvedSession(
                session_id=session_id,
                principal=AccountPrincipal(
                    principal_id=principal_id,
                    username=str(row["username"]),
                    display_name=str(row["display_name"]),
                    status=AccountStatus(str(row["status"])),
                    created_at=cast(datetime, row["created_at"]),
                ),
                capability_revision=int(cast(Any, row["capability_revision"])),
                scopes=scopes,
                organization_ids=organization_ids,
                managed_organization_ids=frozenset(managed),
                platform_capabilities=platform_capabilities,
            )
            connection.commit()
            return resolved
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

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
