"""PostgreSQL ingest persistence adapter preserving transactional constraints."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from hc_data_platform.core.errors import problem
from hc_data_platform.security.psycopg import PsycopgIdempotencyStore

from .internal.postgres_commits import (
    _constraint_name,
    _has_sqlstate,
    _PostgresIngestCommitMixin,
)
from .models import (
    CollectionJob,
    IngestWorkflowLocator,
    ManifestPreflightResultV1,
    RawObjectCommittedV1,
    Rollout,
    UploadObject,
    UploadPart,
    UploadSession,
)
from .persistence import source_recording_duplicate


class PostgresIngestPersistence(_PostgresIngestCommitMixin):
    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._connection_factory = connection_factory
        self.idempotency_store = PsycopgIdempotencyStore(
            connection_factory,
            response_decoder=UploadSession.model_validate,
        )

    def register_source_rollout(self, job: CollectionJob, rollout: Rollout) -> None:
        """Register canonical lineage for an already committed native Raw source."""

        def register(cursor: Any) -> None:
            self._upsert_job(cursor, job)
            self._upsert_rollout(cursor, rollout)

        self._write(register)

    def register_upload(
        self,
        job: CollectionJob,
        rollout: Rollout,
        session: UploadSession,
        upload_object: UploadObject,
        preflight: ManifestPreflightResultV1,
    ) -> UploadSession:
        try:
            with self._db() as (connection, cursor):
                self._upsert_job(cursor, job)
                self._upsert_rollout(cursor, rollout)
                cursor.execute(
                    """
                    INSERT INTO ingest.upload_sessions (
                        session_id, project_id, region_code, rollout_id, data_package_id,
                        object_key, source_type, multipart_upload_id,
                        expected_sha256, expected_size, expected_crc64,
                        manifest_fingerprint, status, etag, failure_code,
                        created_at, updated_at, completed_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s
                    ) ON CONFLICT (project_id, data_package_id) DO NOTHING
                    """,
                    self._session_values(session),
                )
                cursor.execute(
                    """
                    SELECT session_id, project_id, region_code, rollout_id, data_package_id,
                           object_key, source_type, multipart_upload_id,
                           expected_sha256, expected_size, expected_crc64,
                           manifest_fingerprint, status, etag, failure_code,
                           created_at, updated_at, completed_at
                    FROM ingest.upload_sessions
                    WHERE project_id = %s AND data_package_id = %s
                    """,
                    (session.project_id, session.data_package_id),
                )
                persisted = self._model(cursor, cursor.fetchone(), UploadSession)
                if persisted is None:
                    raise RuntimeError("PostgreSQL did not return the registered upload session")
                if (
                    persisted.expected_sha256 != session.expected_sha256
                    or persisted.region_code != session.region_code
                    or persisted.rollout_id != session.rollout_id
                    or persisted.manifest_fingerprint != session.manifest_fingerprint
                    or persisted.source_type != session.source_type
                ):
                    raise problem(
                        status=409,
                        code="ROLLOUT_CONTENT_CONFLICT",
                        title="Rollout content conflict",
                        detail=(
                            "This rollout is already registered with different content or scope."
                        ),
                    )
                if persisted.session_id == session.session_id:
                    self._upsert_upload_object(cursor, upload_object)
                    self._upsert_manifest_preflight(cursor, session.session_id, preflight)
            connection.commit()
            return cast(UploadSession, persisted)
        except Exception as exc:
            if (
                rollout.source_fingerprint is not None
                and _constraint_name(exc) == "rollouts_project_source_fingerprint_uidx"
            ):
                existing = self.get_rollout_by_source_fingerprint(
                    rollout.project_id, rollout.source_fingerprint
                )
                if existing is not None:
                    raise source_recording_duplicate(existing) from exc
            if _has_sqlstate(exc, "23505"):
                raise problem(
                    status=409,
                    code="IMMUTABLE_IDENTITY_CONFLICT",
                    title="Upload identity conflict",
                    detail="The package, rollout, sequence, and object identities are unique.",
                ) from exc
            raise

    def get_collection_job(self, project_id: str, collection_job_id: str) -> CollectionJob | None:
        return self._get_model(
            """
            SELECT project_id, region_code, task_id, collection_job_id, robot_id,
                   status, created_at, updated_at
            FROM ingest.collection_jobs
            WHERE project_id = %s AND collection_job_id = %s
            """,
            (project_id, collection_job_id),
            CollectionJob,
        )

    def save_collection_job(self, job: CollectionJob) -> None:
        self._write(lambda cursor: self._upsert_job(cursor, job))

    def get_rollout(self, project_id: str, rollout_id: str) -> Rollout | None:
        return self._get_model(
            """
            SELECT project_id, region_code, collection_job_id, rollout_id,
                   collection_session_id, recording_request_id, data_package_id,
                   pico_instance_id, sequence_no, robot_id, source_sha256,
                   source_fingerprint,
                   status, created_at, updated_at
            FROM ingest.rollouts WHERE project_id = %s AND rollout_id = %s
            """,
            (project_id, rollout_id),
            Rollout,
        )

    def get_rollout_by_package(self, project_id: str, data_package_id: str) -> Rollout | None:
        return self._get_model(
            """
            SELECT project_id, region_code, collection_job_id, rollout_id,
                   collection_session_id, recording_request_id, data_package_id,
                   pico_instance_id, sequence_no, robot_id, source_sha256,
                   source_fingerprint,
                   status, created_at, updated_at
            FROM ingest.rollouts WHERE project_id = %s AND data_package_id = %s
            """,
            (project_id, data_package_id),
            Rollout,
        )

    def get_rollout_by_source_fingerprint(
        self, project_id: str, source_fingerprint: str
    ) -> Rollout | None:
        return self._get_model(
            """
            SELECT project_id, region_code, collection_job_id, rollout_id,
                   collection_session_id, recording_request_id, data_package_id,
                   pico_instance_id, sequence_no, robot_id, source_sha256,
                   source_fingerprint,
                   status, created_at, updated_at
            FROM ingest.rollouts
            WHERE project_id = %s AND source_fingerprint = %s
              AND duplicate_of_rollout_id IS NULL
            """,
            (project_id, source_fingerprint),
            Rollout,
        )

    def save_rollout(self, rollout: Rollout) -> None:
        self._write(lambda cursor: self._upsert_rollout(cursor, rollout))

    def get_session(self, session_id: str) -> UploadSession | None:
        session = self._get_model(
            """
            SELECT session_id, project_id, region_code, rollout_id, data_package_id,
                   object_key, source_type, multipart_upload_id,
                   expected_sha256, expected_size, expected_crc64,
                   manifest_fingerprint, status, etag, failure_code,
                   created_at, updated_at, completed_at
            FROM ingest.upload_sessions WHERE session_id = %s
            """,
            (session_id,),
            UploadSession,
        )
        if session is None:
            return None
        return cast(UploadSession, session).model_copy(
            update={"workflow": self.get_workflow_trigger(session_id)}
        )

    def find_session(self, project_id: str, rollout_id: str) -> UploadSession | None:
        return self._get_model(
            """
            SELECT session_id, project_id, region_code, rollout_id, data_package_id,
                   object_key, source_type, multipart_upload_id,
                   expected_sha256, expected_size, expected_crc64,
                   manifest_fingerprint, status, etag, failure_code,
                   created_at, updated_at, completed_at
            FROM ingest.upload_sessions WHERE project_id = %s AND rollout_id = %s
            """,
            (project_id, rollout_id),
            UploadSession,
        )

    def find_session_by_package(
        self, project_id: str, data_package_id: str
    ) -> UploadSession | None:
        return self._get_model(
            """
            SELECT session_id, project_id, region_code, rollout_id, data_package_id,
                   object_key, source_type, multipart_upload_id,
                   expected_sha256, expected_size, expected_crc64,
                   manifest_fingerprint, status, etag, failure_code,
                   created_at, updated_at, completed_at
            FROM ingest.upload_sessions
            WHERE project_id = %s AND data_package_id = %s
            """,
            (project_id, data_package_id),
            UploadSession,
        )

    def list_sessions(
        self,
        project_id: str,
        region_code: str,
        *,
        status: str | None = None,
        data_package_id: str | None = None,
        task_ids: tuple[str, ...] | None = None,
        after: tuple[datetime, str] | None = None,
        limit: int = 50,
    ) -> list[UploadSession]:
        clauses = ["project_id = %s", "region_code = %s"]
        params: list[object] = [project_id, region_code]
        if status is not None:
            clauses.append("status = %s")
            params.append(status)
        if data_package_id is not None:
            clauses.append("strpos(lower(data_package_id), lower(%s)) > 0")
            params.append(data_package_id)
        if task_ids is not None:
            clauses.append("""EXISTS (SELECT FROM ingest.manifest_discoveries d
                WHERE d.session_id=upload_sessions.session_id
                  AND d.preflight_json #>> '{manifest,task_id}' = ANY(%s::text[]))""")
            params.append(list(task_ids))
        if after is not None:
            clauses.append("(updated_at, session_id) < (%s, %s::uuid)")
            params.extend(after)
        params.append(limit)
        with self._db() as (connection, cursor):
            cursor.execute(
                f"""
                SELECT session_id, project_id, region_code, rollout_id, data_package_id,
                       object_key, source_type, multipart_upload_id,
                       expected_sha256, expected_size, expected_crc64,
                       manifest_fingerprint, status, etag, failure_code,
                       created_at, updated_at, completed_at
                FROM ingest.upload_sessions
                WHERE {" AND ".join(clauses)}
                ORDER BY updated_at DESC, session_id DESC
                LIMIT %s
                """,
                tuple(params),
            )
            return [
                cast(UploadSession, self._model(cursor, row, UploadSession))
                for row in cursor.fetchall()
            ]

    def save_session(self, session: UploadSession) -> None:
        def save(cursor: Any) -> None:
            cursor.execute(
                """
                INSERT INTO ingest.upload_sessions (
                    session_id, project_id, region_code, rollout_id, data_package_id,
                    object_key, source_type, multipart_upload_id,
                    expected_sha256, expected_size, expected_crc64,
                    manifest_fingerprint, status, etag, failure_code,
                    created_at, updated_at, completed_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s
                ) ON CONFLICT (session_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    etag = EXCLUDED.etag,
                    failure_code = EXCLUDED.failure_code,
                    updated_at = EXCLUDED.updated_at,
                    completed_at = EXCLUDED.completed_at
                WHERE ingest.upload_sessions.project_id = EXCLUDED.project_id
                  AND ingest.upload_sessions.region_code = EXCLUDED.region_code
                  AND ingest.upload_sessions.rollout_id = EXCLUDED.rollout_id
                  AND ingest.upload_sessions.data_package_id = EXCLUDED.data_package_id
                  AND ingest.upload_sessions.object_key = EXCLUDED.object_key
                  AND ingest.upload_sessions.source_type = EXCLUDED.source_type
                  AND ingest.upload_sessions.multipart_upload_id
                      IS NOT DISTINCT FROM EXCLUDED.multipart_upload_id
                """,
                self._session_values(session),
            )
            self._require_write(cursor, "upload session")

        self._write(save)

    def get_upload_object(self, session_id: str) -> UploadObject | None:
        return self._get_model(
            """
            SELECT object_id, session_id, project_id, region_code, rollout_id, object_key,
                   expected_size, expected_sha256, expected_crc64, actual_size,
                   actual_crc64, actual_sha256, etag, status, created_at, updated_at
            FROM ingest.upload_objects WHERE session_id = %s
            """,
            (session_id,),
            UploadObject,
        )

    def save_upload_object(self, upload_object: UploadObject) -> None:
        self._write(lambda cursor: self._upsert_upload_object(cursor, upload_object))

    def list_parts(self, session_id: str) -> list[UploadPart]:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT session_id, project_id, region_code, part_number, status,
                       etag, size, crc64, retry_count, failure_code,
                       authorization_expires_at, updated_at
                FROM ingest.upload_parts WHERE session_id = %s ORDER BY part_number
                """,
                (session_id,),
            )
            return [
                cast(UploadPart, self._model(cursor, row, UploadPart))
                for row in cursor.fetchall()
            ]

    def save_part(self, part: UploadPart) -> None:
        def save(cursor: Any) -> None:
            cursor.execute(
                """
                INSERT INTO ingest.upload_parts (
                    session_id, project_id, region_code, part_number, status,
                    etag, size, crc64, retry_count, failure_code,
                    authorization_expires_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (session_id, part_number) DO UPDATE SET
                    status = EXCLUDED.status,
                    etag = EXCLUDED.etag,
                    size = EXCLUDED.size,
                    crc64 = EXCLUDED.crc64,
                    retry_count = EXCLUDED.retry_count,
                    failure_code = EXCLUDED.failure_code,
                    authorization_expires_at = EXCLUDED.authorization_expires_at,
                    updated_at = EXCLUDED.updated_at
                WHERE ingest.upload_parts.project_id = EXCLUDED.project_id
                  AND ingest.upload_parts.region_code = EXCLUDED.region_code
                """,
                (
                    part.session_id,
                    part.project_id,
                    part.region_code,
                    part.part_number,
                    part.status.value,
                    part.etag,
                    part.size,
                    part.crc64,
                    part.retry_count,
                    part.failure_code,
                    part.authorization_expires_at,
                    part.updated_at,
                ),
            )
            self._require_write(cursor, "upload part")

        self._write(save)

    def save_manifest_preflight(self, session_id: str, result: ManifestPreflightResultV1) -> None:
        self._write(lambda cursor: self._upsert_manifest_preflight(cursor, session_id, result))

    def get_manifest_preflight(self, session_id: str) -> ManifestPreflightResultV1 | None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT preflight_json
                FROM ingest.manifest_discoveries WHERE session_id = %s
                """,
                (session_id,),
            )
            row = cursor.fetchone()
            return None if row is None else ManifestPreflightResultV1.model_validate(row[0])

    def get_committed(self, project_id: str, rollout_id: str) -> RawObjectCommittedV1 | None:
        return self._get_model(
            """
            SELECT project_id, region_code, rollout_id, data_package_id,
                   object_key, manifest_key,
                   source_sha256 AS sha256, file_size, committed_at
            FROM ingest.rollout_objects WHERE project_id = %s AND rollout_id = %s
            """,
            (project_id, rollout_id),
            RawObjectCommittedV1,
        )

    def save_committed(self, event: RawObjectCommittedV1) -> None:
        def save(cursor: Any) -> None:
            cursor.execute(
                """
                INSERT INTO ingest.rollout_objects (
                    project_id, region_code, rollout_id, data_package_id,
                    object_key, manifest_key,
                    source_sha256, crc64, file_size, status, committed_at
                )
                SELECT %s, %s, %s, %s, %s, %s, %s,
                       expected_crc64, %s, 'COMMITTED', %s
                FROM ingest.upload_sessions
                WHERE project_id = %s AND rollout_id = %s
                ON CONFLICT (project_id, rollout_id) DO NOTHING
                """,
                (
                    event.project_id,
                    event.region_code,
                    event.rollout_id,
                    event.data_package_id,
                    event.object_key,
                    event.manifest_key,
                    event.sha256,
                    event.file_size,
                    event.committed_at,
                    event.project_id,
                    event.rollout_id,
                ),
            )
            cursor.execute(
                """
                SELECT source_sha256, data_package_id, object_key, manifest_key
                FROM ingest.rollout_objects
                WHERE project_id = %s AND rollout_id = %s
                """,
                (event.project_id, event.rollout_id),
            )
            row = cursor.fetchone()
            if row is None or tuple(map(str, row)) != (
                event.sha256,
                event.data_package_id,
                event.object_key,
                event.manifest_key,
            ):
                raise problem(
                    status=409,
                    code="ROLLOUT_CONTENT_CONFLICT",
                    title="Rollout content conflict",
                    detail="The committed rollout object is immutable.",
                )

        self._write(save)


    def get_workflow_trigger(self, session_id: str) -> IngestWorkflowLocator | None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT event_id, workflow_id, status, attempts,
                       last_error_code, updated_at
                FROM ingest.workflow_triggers WHERE session_id = %s
                """,
                (session_id,),
            )
            raw = cursor.fetchone()
            return None if raw is None else self._trigger_model(cursor, raw)


    def _write(self, operation: Callable[[Any], None]) -> None:
        try:
            with self._db() as (connection, cursor):
                operation(cursor)
            connection.commit()
        except Exception as exc:
            if _has_sqlstate(exc, "23505"):
                raise problem(
                    status=409,
                    code="IMMUTABLE_IDENTITY_CONFLICT",
                    title="Ingest identity conflict",
                    detail="The immutable ingest identity is already owned by another resource.",
                ) from exc
            raise

    def _get_model(
        self,
        query: str,
        params: tuple[object, ...],
        model: Any,
    ) -> Any | None:
        with self._db() as (connection, cursor):
            cursor.execute(query, params)
            return self._model(cursor, cursor.fetchone(), model)

    @staticmethod
    def _model(cursor: Any, row: Sequence[object] | None, model: Any) -> Any | None:
        if row is None:
            return None
        names = [str(item.name) for item in cursor.description]
        values = [str(value) if isinstance(value, UUID) else value for value in row]
        return model.model_validate(dict(zip(names, values, strict=True)))


    @staticmethod
    def _require_write(cursor: Any, resource: str) -> None:
        if cursor.rowcount != 1:
            raise problem(
                status=409,
                code="IMMUTABLE_IDENTITY_CONFLICT",
                title=f"{resource.title()} identity conflict",
                detail=f"The immutable identity fields of this {resource} cannot be changed.",
            )

