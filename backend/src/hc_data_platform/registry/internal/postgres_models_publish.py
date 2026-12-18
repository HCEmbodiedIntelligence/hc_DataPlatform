"""Publish preflight, version publish, deletion, and audit mixin for PostgresRegistryRepository."""

from __future__ import annotations

import json
from contextlib import AbstractContextManager
from datetime import datetime

from ..models import (
    RobotModelJointMapping,
    RobotModelVersion,
)
from .repository_contracts import (
    ConnectionFactory,
    DbApiConnection,
    DbApiCursor,
    RegistryAuditEvent,
    RobotModelImportCleanup,
    RobotModelPublishPreflightRecord,
    _asset_upload_file,
    _joint_mapping_hash,
    _publish_preflight,
    _row,
    _version,
)


class _PostgresRegistryPublishMixin:
    _connection_factory: ConnectionFactory

    def _db(self) -> AbstractContextManager[tuple[DbApiConnection, DbApiCursor]]:
        raise NotImplementedError

    def find_publish_preflight_by_idempotency(
        self,
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        idempotency_key: str,
    ) -> RobotModelPublishPreflightRecord | None:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT organization_id, project_id, preflight_id, version_id, idempotency_key,
                       request_fingerprint, expected_etag, asset_manifest_hash, mapping_hash,
                       allowed, status, token_hash, checks, expires_at, created_at, consumed_at
                  FROM registry.robot_model_publish_preflights
                 WHERE organization_id = %s AND project_id = %s AND version_id = %s
                   AND idempotency_key = %s
                """,
                (organization_id, project_id, version_id, idempotency_key),
            )
            raw = cursor.fetchone()
            return None if raw is None else _publish_preflight(_row(cursor, raw))

    def create_publish_preflight(self, record: RobotModelPublishPreflightRecord) -> None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                INSERT INTO registry.robot_model_publish_preflights (
                    organization_id, project_id, preflight_id, version_id, idempotency_key,
                    request_fingerprint, expected_etag, asset_manifest_hash, mapping_hash,
                    allowed, status, token_hash, checks, expires_at, created_at, consumed_at
                ) VALUES (
                    %s, %s, %s::uuid, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s
                )
                """,
                (
                    record.organization_id,
                    record.project_id,
                    record.preflight_id,
                    record.version_id,
                    record.idempotency_key,
                    record.request_fingerprint,
                    record.expected_etag,
                    record.asset_manifest_hash,
                    record.mapping_hash,
                    record.allowed,
                    record.status,
                    record.token_hash,
                    json.dumps([item.model_dump(mode="json") for item in record.checks]),
                    record.expires_at,
                    record.created_at,
                    record.consumed_at,
                ),
            )
            connection.commit()

    def publish_robot_model_version(
        self,
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        preflight_id: str,
        token_hash: str,
        idempotency_key: str,
        expected_etag: str,
        occurred_at: datetime,
    ) -> RobotModelVersion:
        """Consume one validated preflight and atomically publish its draft.

        The version, preflight, mapping rows, and model projection all share the
        same transaction.  A consumed token deliberately returns the published
        version for a retry with the original command identity.
        """

        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT organization_id, project_id, preflight_id, version_id, idempotency_key,
                       request_fingerprint, expected_etag, asset_manifest_hash, mapping_hash,
                       allowed, status, token_hash, checks, expires_at, created_at, consumed_at
                  FROM registry.robot_model_publish_preflights
                 WHERE organization_id = %s AND project_id = %s AND preflight_id = %s::uuid
                 FOR UPDATE
                """,
                (organization_id, project_id, preflight_id),
            )
            raw_preflight = cursor.fetchone()
            if raw_preflight is None:
                raise KeyError(preflight_id)
            preflight = _publish_preflight(_row(cursor, raw_preflight))
            if preflight.version_id != version_id:
                raise PermissionError("publish preflight version does not match")
            if preflight.token_hash != token_hash:
                raise PermissionError("publish preflight token does not match")
            if preflight.idempotency_key != idempotency_key:
                raise ValueError("publish idempotency key does not match preflight")

            cursor.execute(
                """
                SELECT version_id, robot_model_id, version_label, lifecycle, asset_availability,
                       publish_readiness, asset_manifest_hash, validation_input_hash, etag,
                       allowed_actions, blocked_reasons
                  FROM registry.robot_model_versions
                 WHERE organization_id = %s AND version_id = %s
                 FOR UPDATE
                """,
                (organization_id, version_id),
            )
            raw_version = cursor.fetchone()
            if raw_version is None:
                raise KeyError(version_id)
            version = _version(_row(cursor, raw_version))
            if preflight.status == "CONSUMED":
                connection.commit()
                return version
            if preflight.status != "ISSUED" or preflight.expires_at <= occurred_at:
                raise TimeoutError("publish preflight has expired")
            if preflight.expected_etag != expected_etag or version.etag != expected_etag:
                raise ValueError("robot model version etag does not match")
            if not preflight.allowed or version.lifecycle != "DRAFT":
                raise ValueError("robot model version cannot be published")
            if version.asset_manifest_hash != preflight.asset_manifest_hash:
                raise ValueError("robot model asset manifest changed")
            cursor.execute(
                """
                SELECT source_joint_name, target_joint_name, direction
                  FROM registry.robot_model_joint_mappings
                 WHERE organization_id = %s AND project_id = %s AND version_id = %s
                 ORDER BY source_joint_name
                """,
                (organization_id, project_id, version_id),
            )
            mappings = tuple(
                RobotModelJointMapping(
                    source_joint_name=str(row["source_joint_name"]),
                    target_joint_name=str(row["target_joint_name"]),
                    direction=str(row["direction"]),
                )
                for raw in cursor.fetchall()
                for row in (_row(cursor, raw),)
            )
            if _joint_mapping_hash(mappings) != preflight.mapping_hash:
                raise ValueError("robot model joint mappings changed")
            cursor.execute(
                """
                UPDATE registry.robot_model_versions
                   SET lifecycle = 'PUBLISHED', publish_readiness = 'READY',
                       revision = revision + 1,
                       etag = '"registry:' || version_id || ':' || (revision + 1)::text || '"',
                       updated_at = %s
                 WHERE organization_id = %s AND version_id = %s
                """,
                (occurred_at, organization_id, version_id),
            )
            cursor.execute(
                """
                UPDATE registry.robot_models
                   SET current_published_version_id = %s
                 WHERE organization_id = %s AND model_id = %s
                """,
                (version_id, organization_id, version.robot_model_id),
            )
            cursor.execute(
                """
                UPDATE registry.robot_model_publish_preflights
                   SET status = 'CONSUMED', consumed_at = %s
                 WHERE organization_id = %s AND project_id = %s AND preflight_id = %s::uuid
                """,
                (occurred_at, organization_id, project_id, preflight_id),
            )
            cursor.execute(
                """
                SELECT version_id, robot_model_id, version_label, lifecycle, asset_availability,
                       publish_readiness, asset_manifest_hash, validation_input_hash, etag,
                       allowed_actions, blocked_reasons
                  FROM registry.robot_model_versions
                 WHERE organization_id = %s AND version_id = %s
                """,
                (organization_id, version_id),
            )
            updated = cursor.fetchone()
            if updated is None:
                raise KeyError(version_id)
            connection.commit()
            return _version(_row(cursor, updated))

    def delete_robot_model(
        self, *, organization_id: str, project_id: str, model_id: str
    ) -> RobotModelImportCleanup:
        with self._db() as (connection, cursor):
            try:
                cursor.execute(
                    """SELECT model_id FROM registry.robot_models
                       WHERE organization_id = %s AND model_id = %s FOR UPDATE""",
                    (organization_id, model_id),
                )
                if cursor.fetchone() is None:
                    connection.commit()
                    return RobotModelImportCleanup(files=())
                cursor.execute(
                    """SELECT version_id FROM registry.robot_model_versions
                       WHERE organization_id = %s AND robot_model_id = %s
                       ORDER BY version_id FOR UPDATE""",
                    (organization_id, model_id),
                )
                versions = [str(_row(cursor, row)["version_id"]) for row in cursor.fetchall()]
                files = []
                for version_id in versions:
                    if self._binding_usage(cursor, organization_id, version_id):
                        raise ValueError("robot model is in use")
                    cleanup = self._delete_version(cursor, organization_id, version_id)
                    files.extend(cleanup.files)
                cursor.execute(
                    "DELETE FROM registry.robot_models WHERE organization_id = %s AND model_id = %s",
                    (organization_id, model_id),
                )
                connection.commit()
                return RobotModelImportCleanup(files=tuple(files))
            except Exception as exc:
                connection.rollback()
                if getattr(exc, "sqlstate", None) == "23503":
                    raise ValueError("robot model is in use") from exc
                raise

    def discard_robot_model_import(
        self,
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        fallback_version_id: str | None,
    ) -> RobotModelImportCleanup | None:
        """Delete an unbound import version and return its owned storage objects."""

        del project_id
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT version.robot_model_id, version.lifecycle,
                       model.current_published_version_id
                  FROM registry.robot_model_versions AS version
                  JOIN registry.robot_models AS model
                    ON model.organization_id = version.organization_id
                   AND model.model_id = version.robot_model_id
                 WHERE version.organization_id = %s AND version.version_id = %s
                 FOR UPDATE OF version, model
                """,
                (organization_id, version_id),
            )
            raw_version = cursor.fetchone()
            if raw_version is None:
                connection.commit()
                return None
            version_row = _row(cursor, raw_version)
            model_id = str(version_row["robot_model_id"])
            lifecycle = str(version_row["lifecycle"])
            current_published_version_id = (
                None
                if version_row["current_published_version_id"] is None
                else str(version_row["current_published_version_id"])
            )
            if lifecycle not in {"DRAFT", "PUBLISHED"}:
                raise ValueError("robot model import is in use")

            if fallback_version_id is not None:
                if fallback_version_id == version_id:
                    raise ValueError("robot model fallback version is invalid")
                cursor.execute(
                    """
                    SELECT 1
                      FROM registry.robot_model_versions
                     WHERE organization_id = %s AND version_id = %s
                       AND robot_model_id = %s AND lifecycle = 'PUBLISHED'
                    """,
                    (organization_id, fallback_version_id, model_id),
                )
                if cursor.fetchone() is None:
                    raise ValueError("robot model fallback version is invalid")

            if self._binding_usage(cursor, organization_id, version_id):
                raise ValueError("robot model import is in use")

            if current_published_version_id == version_id:
                cursor.execute(
                    """
                    UPDATE registry.robot_models
                       SET current_published_version_id = %s, updated_at = now()
                     WHERE organization_id = %s AND model_id = %s
                    """,
                    (fallback_version_id, organization_id, model_id),
                )
            cleanup = self._delete_version(cursor, organization_id, version_id)
            cursor.execute(
                """
                DELETE FROM registry.robot_models AS model
                 WHERE model.organization_id = %s AND model.model_id = %s
                   AND NOT EXISTS (
                       SELECT 1
                         FROM registry.robot_model_versions AS version
                        WHERE version.organization_id = model.organization_id
                          AND version.robot_model_id = model.model_id
                   )
                """,
                (organization_id, model_id),
            )
            connection.commit()
            return cleanup

    @staticmethod
    def _delete_version(
        cursor: DbApiCursor,
        organization_id: str,
        version_id: str,
    ) -> RobotModelImportCleanup:
        cursor.execute(
            """
            SELECT file.relative_path, file.role, file.media_type,
                   file.expected_size, file.expected_sha256, file.object_key,
                   file.multipart_upload_id, file.status,
                   file.completed_etag, file.completed_at
              FROM registry.robot_model_asset_upload_files AS file
              JOIN registry.robot_model_asset_uploads AS upload
                ON upload.organization_id = file.organization_id
               AND upload.upload_id = file.upload_id
             WHERE upload.organization_id = %s AND upload.version_id = %s
             ORDER BY file.upload_id, file.relative_path
            """,
            (organization_id, version_id),
        )
        cleanup = RobotModelImportCleanup(
            files=tuple(_asset_upload_file(_row(cursor, raw)) for raw in cursor.fetchall())
        )

        cursor.execute(
            """
            DELETE FROM registry.robot_model_publish_preflights
             WHERE organization_id = %s AND version_id = %s
            """,
            (organization_id, version_id),
        )
        cursor.execute(
            """
            DELETE FROM registry.robot_model_command_receipts
             WHERE organization_id = %s
               AND (version_id = %s OR response ->> 'id' = %s)
            """,
            (organization_id, version_id, version_id),
        )
        cursor.execute(
            """
            DELETE FROM registry.robot_model_joint_mappings
             WHERE organization_id = %s AND version_id = %s
            """,
            (organization_id, version_id),
        )
        cursor.execute(
            """
            DELETE FROM registry.robot_model_assets
             WHERE organization_id = %s AND version_id = %s
            """,
            (organization_id, version_id),
        )
        cursor.execute(
            """
            DELETE FROM registry.robot_model_asset_uploads
             WHERE organization_id = %s AND version_id = %s
            """,
            (organization_id, version_id),
        )
        cursor.execute(
            """
            DELETE FROM registry.robot_model_versions
             WHERE organization_id = %s AND version_id = %s
            """,
            (organization_id, version_id),
        )
        return cleanup

    def append_audit(self, event: RegistryAuditEvent) -> None:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                INSERT INTO registry.audit_events (
                    organization_id, project_id, actor_id, action, resource_type, resource_id,
                    request_id, outcome, occurred_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    event.organization_id,
                    event.project_id,
                    event.actor_id,
                    event.action,
                    event.resource_type,
                    event.resource_id,
                    event.request_id,
                    event.outcome,
                    event.occurred_at,
                ),
            )
            connection.commit()
