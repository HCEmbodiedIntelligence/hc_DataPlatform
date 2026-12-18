"""PostgreSQL repository for robot ingest."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import cast

from ..models import (
    IdentityState,
    RobotCredentialSummary,
    RobotIngestAttempt,
    RobotIngestAuthContext,
    RobotIngestIdentity,
    RobotIngestStatistics,
    RobotIngestUpload,
    UploadTarget,
)
from .onboarding_models import OnboardingFacts
from .postgres_uploads import _PostgresRobotIngestUploadsMixin
from .repository_contracts import (
    AuthenticationResult,
    DbApiConnection,
    DbApiCursor,
    RobotIngestConflict,
    RobotIngestIdentityMissing,
    _CredentialRecord,
    _document,
    _json,
    _row,
)
from .repository_memory import InMemoryRobotIngestRepository


class PostgresRobotIngestRepository(_PostgresRobotIngestUploadsMixin):
    """Scoped persistence plus two narrow SECURITY DEFINER bootstrap lookups."""

    def __init__(
        self,
        scoped_connection_factory: Callable[[], DbApiConnection],
        bootstrap_connection_factory: Callable[[], DbApiConnection],
    ) -> None:
        self._scoped = scoped_connection_factory
        self._bootstrap = bootstrap_connection_factory

    @classmethod
    def from_dsn(
        cls,
        dsn: str,
        scoped_connection_factory: Callable[[], DbApiConnection],
    ) -> PostgresRobotIngestRepository:
        from hc_data_platform.core.dbapi import normalize_postgres_dsn

        normalized = normalize_postgres_dsn(dsn)

        def bootstrap() -> DbApiConnection:
            from hc_data_platform.core.dbapi import pooled_psycopg_connect

            connection = pooled_psycopg_connect(normalized)
            connection.execute(
                """SELECT set_config('app.platform_admin', 'true', false),
                          set_config('app.organization_id', '', false),
                          set_config('app.project_id', '', false),
                          set_config('app.region_code', '', false)"""
            )
            return cast(DbApiConnection, connection)

        return cls(scoped_connection_factory, bootstrap)

    @contextmanager
    def _db(self, *, bootstrap: bool = False) -> Iterator[tuple[DbApiConnection, DbApiCursor]]:
        connection = (self._bootstrap if bootstrap else self._scoped)()
        cursor = connection.cursor()
        try:
            yield connection, cursor
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def onboarding_facts(
        self, organization_id: str, *, legacy_scopes: tuple[tuple[str, str], ...] = ()
    ) -> tuple[OnboardingFacts, ...]:
        from ..onboarding_repository import read_facts

        return read_facts(self._scoped, organization_id, legacy_scopes)

    def heartbeat(
        self,
        organization_id: str,
        identity_id: str,
        observed_at: datetime,
        activity_expires_at: datetime | None,
    ) -> None:
        from ..onboarding_repository import heartbeat

        heartbeat(self._scoped, organization_id, identity_id, observed_at, activity_expires_at)

    def successful_volume(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str,
        start: datetime,
        end: datetime,
        robot_id: str | None,
    ) -> tuple[int, int]:
        from ..onboarding_repository import volume

        return volume(
            self._scoped,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            start=start,
            end=end,
            robot_id=robot_id,
        )

    def _one(
        self, query: str, params: Sequence[object], *, bootstrap: bool = False
    ) -> dict[str, object] | None:
        with self._db(bootstrap=bootstrap) as (connection, cursor):
            cursor.execute(query, params)
            raw = cursor.fetchone()
            if bootstrap:
                # Robot authentication is a SECURITY DEFINER lookup that also records
                # last-authenticated/last-seen observations. Persist those writes;
                # read-only bootstrap resolvers are safe to commit as empty transactions.
                connection.commit()
            return None if raw is None else _row(cursor, raw)

    def create_identity(self, identity: RobotIngestIdentity) -> RobotIngestIdentity:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                INSERT INTO ingest.robot_ingest_identities (
                    organization_id, ingest_identity_id, robot_id, state,
                    credential_revision, identity_document, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                ON CONFLICT DO NOTHING RETURNING ingest_identity_id
                """,
                (
                    identity.organization_id,
                    identity.ingest_identity_id,
                    identity.robot_id,
                    identity.state.value,
                    identity.credential_revision,
                    _document(identity),
                    identity.created_at,
                    identity.updated_at,
                ),
            )
            if cursor.fetchone() is None:
                raise RobotIngestConflict("robot ingest identity already exists")
            connection.commit()
            return identity

    def save_identity(
        self, identity: RobotIngestIdentity, *, changed_fields: tuple[str, ...] | None = None
    ) -> RobotIngestIdentity:
        with self._db() as (connection, cursor):
            cursor.execute(
                """SELECT identity_document FROM ingest.robot_ingest_identities
                WHERE organization_id=%s AND ingest_identity_id=%s AND deleted_at IS NULL
                FOR UPDATE""",
                (identity.organization_id, identity.ingest_identity_id),
            )
            raw = cursor.fetchone()
            if raw is None:
                raise RobotIngestIdentityMissing(identity.ingest_identity_id)
            if changed_fields is not None:
                current = RobotIngestIdentity.model_validate(
                    _json(_row(cursor, raw)["identity_document"])
                )
                identity = current.model_copy(
                    update={key: getattr(identity, key) for key in changed_fields}
                )
            cursor.execute(
                """
                UPDATE ingest.robot_ingest_identities
                   SET state = %s, credential_revision = %s, identity_document = %s::jsonb,
                       updated_at = %s, last_authenticated_at = %s, last_seen_at = %s,
                       last_upload_at = %s
                 WHERE organization_id = %s AND ingest_identity_id = %s AND deleted_at IS NULL
                 RETURNING ingest_identity_id
                """,
                (
                    identity.state.value,
                    identity.credential_revision,
                    _document(identity),
                    identity.updated_at,
                    identity.last_authenticated_at,
                    identity.last_seen_at,
                    identity.last_upload_at,
                    identity.organization_id,
                    identity.ingest_identity_id,
                ),
            )
            if cursor.fetchone() is None:
                raise RobotIngestIdentityMissing(identity.ingest_identity_id)
            connection.commit()
            return identity

    def get_identity(
        self, organization_id: str, ingest_identity_id: str
    ) -> RobotIngestIdentity | None:
        row = self._one(
            """SELECT identity_document FROM ingest.robot_ingest_identities
                 WHERE organization_id = %s AND ingest_identity_id = %s
                   AND deleted_at IS NULL""",
            (organization_id, ingest_identity_id),
        )
        return (
            None
            if row is None
            else RobotIngestIdentity.model_validate(_json(row["identity_document"]))
        )

    def list_identities(self, organization_id: str) -> tuple[RobotIngestIdentity, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """SELECT identity_document FROM ingest.robot_ingest_identities
                     WHERE organization_id = %s AND deleted_at IS NULL
                     ORDER BY updated_at DESC, ingest_identity_id""",
                (organization_id,),
            )
            return tuple(
                RobotIngestIdentity.model_validate(_json(_row(cursor, raw)["identity_document"]))
                for raw in cursor.fetchall()
            )

    def find_identity(self, organization_id: str, robot_id: str) -> RobotIngestIdentity | None:
        row = self._one(
            """SELECT identity_document FROM ingest.robot_ingest_identities
                 WHERE organization_id = %s AND robot_id = %s AND deleted_at IS NULL""",
            (organization_id, robot_id),
        )
        return (
            None
            if row is None
            else RobotIngestIdentity.model_validate(_json(row["identity_document"]))
        )

    def delete_identity(self, organization_id: str, ingest_identity_id: str, now: datetime) -> bool:
        with self._db() as (connection, cursor):
            cursor.execute(
                """UPDATE ingest.robot_ingest_identities
                      SET state = 'DISABLED', deleted_at = %s, updated_at = %s,
                          identity_document = identity_document || %s::jsonb
                    WHERE organization_id = %s AND ingest_identity_id = %s
                      AND deleted_at IS NULL
                    RETURNING ingest_identity_id""",
                (
                    now,
                    now,
                    json.dumps({"state": "DISABLED", "updated_at": now.isoformat()}),
                    organization_id,
                    ingest_identity_id,
                ),
            )
            if cursor.fetchone() is None:
                cursor.execute(
                    """SELECT ingest_identity_id FROM ingest.robot_ingest_identities
                        WHERE organization_id = %s AND ingest_identity_id = %s""",
                    (organization_id, ingest_identity_id),
                )
                found = cursor.fetchone() is not None
            else:
                found = True
                cursor.execute(
                    """UPDATE ingest.robot_ingest_credentials
                          SET state = 'REVOKED', revoked_at = %s
                        WHERE organization_id = %s AND ingest_identity_id = %s
                          AND state = 'ACTIVE'""",
                    (now, organization_id, ingest_identity_id),
                )
            connection.commit()
            return found

    def issue_credential(
        self,
        *,
        identity: RobotIngestIdentity,
        summary: RobotCredentialSummary,
        token_digest: str,
        revoke_previous: bool,
        only_if_missing: bool = False,
        request_key: str | None = None,
        expected_policy: str | None = None,
        secret_ciphertext: str | None = None,
    ) -> tuple[RobotIngestIdentity, RobotCredentialSummary | None]:
        with self._db() as (connection, cursor):
            cursor.execute(
                """SELECT identity_document FROM ingest.robot_ingest_identities
                    WHERE organization_id = %s AND ingest_identity_id = %s
                      AND deleted_at IS NULL FOR UPDATE""",
                (identity.organization_id, identity.ingest_identity_id),
            )
            raw = cursor.fetchone()
            if raw is None:
                raise RobotIngestIdentityMissing(identity.ingest_identity_id)
            current = RobotIngestIdentity.model_validate(
                _json(_row(cursor, raw)["identity_document"])
            )
            if expected_policy is not None:
                from ..connections import policy, reject

                if current.state is not IdentityState.ENABLED or policy(current) != expected_policy:
                    reject("CONNECTION_PERMISSION_CHANGED", "上传权限已变化，请重新生成连接链接")
            if request_key:
                cursor.execute(
                    """SELECT 1 FROM ingest.robot_credential_requests
                    WHERE organization_id=%s AND ingest_identity_id=%s AND request_key=%s""",
                    (identity.organization_id, identity.ingest_identity_id, request_key),
                )
                if cursor.fetchone() is not None:
                    return current, None
                cursor.execute(
                    """INSERT INTO ingest.robot_credential_requests
                    (organization_id, ingest_identity_id, request_key, created_at)
                    VALUES (%s,%s,%s,%s)""",
                    (
                        identity.organization_id,
                        identity.ingest_identity_id,
                        request_key,
                        summary.issued_at,
                    ),
                )
            if only_if_missing:
                cursor.execute(
                    """SELECT 1 FROM ingest.robot_ingest_credentials
                    WHERE organization_id=%s AND ingest_identity_id=%s AND state='ACTIVE'
                    AND (expires_at IS NULL OR expires_at>%s) LIMIT 1""",
                    (identity.organization_id, identity.ingest_identity_id, summary.issued_at),
                )
                if cursor.fetchone() is not None or current.state is IdentityState.DISABLED:
                    connection.commit()
                    return current, None
            summary = summary.model_copy(
                update={
                    "credential_version": current.credential_revision + 1,
                    "reveal_available": secret_ciphertext is not None,
                }
            )
            identity = current.model_copy(
                update={
                    "credential_revision": summary.credential_version,
                    "updated_at": summary.issued_at,
                }
            )
            if revoke_previous:
                cursor.execute(
                    """UPDATE ingest.robot_ingest_credentials
                          SET state = 'REVOKED', revoked_at = %s
                        WHERE organization_id = %s AND ingest_identity_id = %s
                          AND state = 'ACTIVE'""",
                    (summary.issued_at, identity.organization_id, identity.ingest_identity_id),
                )
            cursor.execute(
                """
                INSERT INTO ingest.robot_ingest_credentials (
                    credential_id, organization_id, ingest_identity_id, credential_version,
                    token_prefix, token_digest, state, issued_at, expires_at,
                    issuance_key, secret_ciphertext
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    summary.credential_id,
                    identity.organization_id,
                    identity.ingest_identity_id,
                    summary.credential_version,
                    summary.token_prefix,
                    token_digest,
                    summary.state.value,
                    summary.issued_at,
                    summary.expires_at,
                    request_key,
                    secret_ciphertext,
                ),
            )
            cursor.execute(
                """UPDATE ingest.robot_ingest_identities
                      SET credential_revision = %s, identity_document = %s::jsonb,
                          updated_at = %s
                    WHERE organization_id = %s AND ingest_identity_id = %s""",
                (
                    identity.credential_revision,
                    _document(identity),
                    identity.updated_at,
                    identity.organization_id,
                    identity.ingest_identity_id,
                ),
            )
            connection.commit()
            return identity, summary

    def revoke_credential(
        self, *, organization_id: str, ingest_identity_id: str, credential_id: str, now: datetime
    ) -> RobotCredentialSummary | None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """SELECT ingest_identity_id FROM ingest.robot_ingest_identities
                WHERE organization_id=%s AND ingest_identity_id=%s FOR UPDATE""",
                (organization_id, ingest_identity_id),
            )
            cursor.execute(
                """UPDATE ingest.robot_ingest_credentials
                      SET state = 'REVOKED', revoked_at = COALESCE(revoked_at, %s)
                    WHERE organization_id = %s AND ingest_identity_id = %s
                      AND credential_id = %s
                RETURNING credential_id, credential_version, state, token_prefix, issued_at,
                          expires_at, revoked_at, last_authenticated_at""",
                (now, organization_id, ingest_identity_id, credential_id),
            )
            raw = cursor.fetchone()
            connection.commit()
            return None if raw is None else RobotCredentialSummary.model_validate(_row(cursor, raw))

    def list_credentials(
        self, organization_id: str, ingest_identity_id: str
    ) -> tuple[RobotCredentialSummary, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """SELECT credential_id, credential_version, state, token_prefix, issued_at,
                          expires_at, revoked_at, last_authenticated_at,
                          secret_ciphertext IS NOT NULL AS reveal_available
                     FROM ingest.robot_ingest_credentials
                    WHERE organization_id = %s AND ingest_identity_id = %s
                      AND deleted_at IS NULL
                    ORDER BY credential_version DESC""",
                (organization_id, ingest_identity_id),
            )
            return tuple(
                RobotCredentialSummary.model_validate(_row(cursor, raw))
                for raw in cursor.fetchall()
            )

    def credential_record(
        self, organization_id: str, ingest_identity_id: str, credential_id: str
    ) -> _CredentialRecord | None:
        row = self._one(
            """SELECT * FROM ingest.robot_ingest_credentials
            WHERE organization_id=%s AND ingest_identity_id=%s AND credential_id=%s
              AND deleted_at IS NULL""",
            (organization_id, ingest_identity_id, credential_id),
        )
        if row is None:
            return None
        summary = RobotCredentialSummary.model_validate(
            {
                **{key: row[key] for key in RobotCredentialSummary.model_fields if key in row},
                "reveal_available": row["secret_ciphertext"] is not None,
            }
        )
        return _CredentialRecord(
            organization_id,
            ingest_identity_id,
            summary,
            str(row["token_digest"]),
            cast(str | None, row["secret_ciphertext"]),
        )

    def cache_credential_secret(
        self, auth: RobotIngestAuthContext, token_digest: str, ciphertext: str, now: datetime
    ) -> None:
        # A legacy token can be encrypted only after actual authentication. Concurrent
        # revocation/deletion wins; no old credential or identity can be reactivated.
        with self._bootstrap() as db, db.cursor() as cursor:
            cursor.execute(
                """UPDATE ingest.robot_ingest_credentials c SET secret_ciphertext=%s
                WHERE c.organization_id=%s AND c.ingest_identity_id=%s AND c.credential_id=%s
                  AND c.token_digest=%s AND c.secret_ciphertext IS NULL AND c.deleted_at IS NULL
                  AND c.state='ACTIVE' AND (c.expires_at IS NULL OR c.expires_at>%s)
                  AND EXISTS (SELECT 1 FROM ingest.robot_ingest_identities i
                    WHERE i.organization_id=c.organization_id
                      AND i.ingest_identity_id=c.ingest_identity_id
                      AND i.state='ENABLED' AND i.deleted_at IS NULL)""",
                (
                    ciphertext,
                    auth.organization_id,
                    auth.ingest_identity_id,
                    auth.credential_id,
                    token_digest,
                    now,
                ),
            )

    def delete_credential(
        self, organization_id: str, ingest_identity_id: str, credential_id: str, now: datetime
    ) -> bool:
        with self._scoped() as db, db.cursor() as cursor:
            cursor.execute(
                """SELECT ingest_identity_id FROM ingest.robot_ingest_identities
                WHERE organization_id=%s AND ingest_identity_id=%s FOR UPDATE""",
                (organization_id, ingest_identity_id),
            )
            cursor.execute(
                """SELECT state, expires_at, deleted_at FROM ingest.robot_ingest_credentials
                WHERE organization_id=%s AND ingest_identity_id=%s AND credential_id=%s
                FOR UPDATE""",
                (organization_id, ingest_identity_id, credential_id),
            )
            row = cursor.fetchone()
            if row is None:
                return False
            if row[2] is not None:
                return True
            if row[0] == "ACTIVE" and (row[1] is None or row[1] > now):
                raise RobotIngestConflict("revoke credential before deleting")
            cursor.execute(
                """UPDATE ingest.robot_ingest_credentials SET deleted_at=%s,
                state='REVOKED', revoked_at=COALESCE(revoked_at,%s), secret_ciphertext=NULL
                WHERE organization_id=%s AND ingest_identity_id=%s AND credential_id=%s""",
                (now, now, organization_id, ingest_identity_id, credential_id),
            )
            return True

    def authenticate(
        self, *, credential_id: str, token_digest: str, now: datetime
    ) -> AuthenticationResult:
        row = self._one(
            """SELECT a.*, c.secret_ciphertext IS NULL AS secret_missing
            FROM ingest.authenticate_robot_ingest_credential(%s, %s, %s) a
            LEFT JOIN ingest.robot_ingest_credentials c ON c.credential_id=a.credential_id
            WHERE NOT access_control.directory_retired(a.identity_document->>'organization_id','')""",
            (credential_id, token_digest, now),
            bootstrap=True,
        )
        if row is None or row.get("identity_document") is None:
            return AuthenticationResult(
                None, str(row.get("failure_code")) if row else "ROBOT_CREDENTIAL_INVALID"
            )
        identity = RobotIngestIdentity.model_validate(_json(row["identity_document"]))
        return AuthenticationResult(
            RobotIngestAuthContext(
                organization_id=identity.organization_id,
                authenticated_robot_id=identity.robot_id,
                ingest_identity_id=identity.ingest_identity_id,
                credential_id=str(row["credential_id"]),
                credential_version=cast(int, row["credential_version"]),
                allowed_transports=identity.allowed_transports,
                allowed_formats=identity.allowed_formats,
                upload_policy=identity.upload_policy,
            ),
            secret_missing=bool(row["secret_missing"]),
        )

    def resolve_upload_target(self, collection_task_id: str) -> UploadTarget | None:
        row = self._one(
            """SELECT t.* FROM collection_tasks.resolve_robot_upload_target(%s) t
               WHERE NOT access_control.directory_retired(t.organization_id,t.project_id)""",
            (collection_task_id,),
            bootstrap=True,
        )
        return (
            None
            if row is None
            else UploadTarget.model_validate(
                {**row, "processing_config": _json(row.get("processing_config") or {})}
            )
        )

    def resolve_collection_job(
        self,
        *,
        target: UploadTarget,
        robot_id: str,
        collection_job_id: str | None,
        generated_collection_job_id: str,
        now: datetime,
    ) -> str:
        with self._db() as (connection, cursor):
            if collection_job_id is not None:
                cursor.execute(
                    """SELECT task_id, robot_id, region_code FROM ingest.collection_jobs
                         WHERE organization_id = %s AND project_id = %s
                           AND collection_job_id = %s""",
                    (target.organization_id, target.project_id, collection_job_id),
                )
                raw = cursor.fetchone()
                if raw is None:
                    raise RobotIngestConflict("collection job does not match task and robot")
                values = _row(cursor, raw)
                if (
                    values["task_id"] != target.collection_task_id
                    or values["robot_id"] != robot_id
                    or values["region_code"] != target.region_code
                ):
                    raise RobotIngestConflict("collection job does not match task and robot")
                return collection_job_id
            cursor.execute(
                """SELECT collection_job_id FROM ingest.collection_jobs
                     WHERE organization_id = %s AND project_id = %s AND task_id = %s
                       AND region_code = %s AND robot_id = %s
                       AND status NOT IN ('COMPLETED', 'FAILED', 'CANCELLED')
                     ORDER BY updated_at DESC, collection_job_id LIMIT 1""",
                (
                    target.organization_id,
                    target.project_id,
                    target.collection_task_id,
                    target.region_code,
                    robot_id,
                ),
            )
            raw = cursor.fetchone()
            if raw is not None:
                return str(_row(cursor, raw)["collection_job_id"])
            cursor.execute(
                """INSERT INTO ingest.collection_jobs (
                       organization_id, project_id, region_code, task_id, collection_job_id,
                       robot_id, status, created_at, updated_at
                   ) VALUES (%s, %s, %s, %s, %s, %s, 'REGISTERED', %s, %s)
                   ON CONFLICT DO NOTHING RETURNING collection_job_id""",
                (
                    target.organization_id,
                    target.project_id,
                    target.region_code,
                    target.collection_task_id,
                    generated_collection_job_id,
                    robot_id,
                    now,
                    now,
                ),
            )
            connection.commit()
            return generated_collection_job_id

    def get_upload(
        self, organization_id: str, upload_id: str, ingest_identity_id: str
    ) -> RobotIngestUpload | None:
        row = self._one(
            "SELECT upload_document FROM ingest.resolve_robot_ingest_upload(%s, %s, %s)",
            (organization_id, upload_id, ingest_identity_id),
            bootstrap=True,
        )
        return (
            None if row is None else RobotIngestUpload.model_validate(_json(row["upload_document"]))
        )

    def find_upload(
        self,
        *,
        organization_id: str,
        ingest_identity_id: str,
        collection_task_id: str,
        client_upload_id: str,
    ) -> RobotIngestUpload | None:
        row = self._one(
            """SELECT upload_document FROM ingest.robot_ingest_uploads
                 WHERE organization_id = %s AND ingest_identity_id = %s
                   AND collection_task_id = %s
                   AND client_upload_id = %s""",
            (organization_id, ingest_identity_id, collection_task_id, client_upload_id),
        )
        return (
            None if row is None else RobotIngestUpload.model_validate(_json(row["upload_document"]))
        )

    def list_uploads(
        self,
        *,
        organization_id: str,
        project_id: str | None = None,
        region_code: str | None = None,
        robot_id: str | None = None,
        collection_task_id: str | None = None,
        source_format: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
    ) -> tuple[RobotIngestUpload, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """SELECT upload_document FROM ingest.robot_ingest_uploads
                     WHERE organization_id = %s
                       AND (%s::text IS NULL OR project_id = %s)
                       AND (%s::text IS NULL OR region_code = %s)
                       AND (%s::text IS NULL OR robotics.robot_reference_owner(organization_id,
                       'upload',project_id,region_code,upload_id,authenticated_robot_id) = %s)
                       AND (%s::text IS NULL OR collection_task_id = %s)
                       AND (%s::text IS NULL OR source_format = %s)
                       AND (%s::timestamptz IS NULL OR created_at >= %s)
                       AND (%s::timestamptz IS NULL OR created_at < %s)
                     ORDER BY created_at DESC, upload_id""",
                (
                    organization_id,
                    project_id,
                    project_id,
                    region_code,
                    region_code,
                    robot_id,
                    robot_id,
                    collection_task_id,
                    collection_task_id,
                    source_format,
                    source_format,
                    created_from,
                    created_from,
                    created_to,
                    created_to,
                ),
            )
            return tuple(
                RobotIngestUpload.model_validate(_json(_row(cursor, raw)["upload_document"]))
                for raw in cursor.fetchall()
            )

    def list_attempts(
        self,
        *,
        organization_id: str,
        project_id: str | None = None,
        region_code: str | None = None,
        robot_id: str | None = None,
    ) -> tuple[RobotIngestAttempt, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """SELECT attempt_document FROM ingest.robot_ingest_attempts
                     WHERE organization_id = %s
                       AND (%s::text IS NULL OR project_id IS NULL OR project_id = %s)
                       AND (%s::text IS NULL OR region_code IS NULL OR region_code = %s)
                       AND (%s::text IS NULL
                            OR authenticated_robot_id = %s
                            OR request_robot_id = %s)
                     ORDER BY occurred_at DESC, attempt_id""",
                (
                    organization_id,
                    project_id,
                    project_id,
                    region_code,
                    region_code,
                    robot_id,
                    robot_id,
                    robot_id,
                ),
            )
            return tuple(
                RobotIngestAttempt.model_validate(_json(_row(cursor, raw)["attempt_document"]))
                for raw in cursor.fetchall()
            )

    def statistics(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str,
        robot_id: str,
        collection_task_id: str | None = None,
        source_format: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
    ) -> RobotIngestStatistics:
        # Keep the definition identical to the in-memory implementation and make it easy
        # to add task/time filters without embedding divergent SQL rate semantics.
        memory = InMemoryRobotIngestRepository()
        memory._uploads = {
            item.upload_id: item
            for item in self.list_uploads(
                organization_id=organization_id,
                project_id=project_id,
                region_code=region_code,
                robot_id=robot_id,
                collection_task_id=collection_task_id,
                source_format=source_format,
                created_from=created_from,
                created_to=created_to,
            )
        }
        memory._attempts = list(
            self.list_attempts(
                organization_id=organization_id,
                project_id=project_id,
                region_code=region_code,
                robot_id=robot_id,
            )
        )
        return memory.statistics(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            robot_id=robot_id,
            collection_task_id=collection_task_id,
            source_format=source_format,
            created_from=created_from,
            created_to=created_to,
        )
