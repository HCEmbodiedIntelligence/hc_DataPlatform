"""PostgreSQL model, version, mapping, and publish operations for PostgresRegistryRepository."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from typing import cast
from uuid import uuid4

from ..models import (
    RobotModelDraftScope,
    RobotModelJointMapping,
    RobotModelSummary,
    RobotModelVersion,
)
from ..repository import (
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


class _PostgresRegistryModelsMixin:
    _connection_factory: ConnectionFactory

    @contextmanager
    def _db(self) -> Iterator[tuple[DbApiConnection, DbApiCursor]]:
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

    def has_organization_project(self, *, organization_id: str, project_id: str) -> bool:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT 1
                  FROM registry.organization_projects
                 WHERE organization_id = %s AND project_id = %s
                """,
                (organization_id, project_id),
            )
            return cursor.fetchone() is not None

    def create_robot_model(
        self,
        *,
        organization_id: str,
        project_id: str,
        model_id: str,
        version_id: str,
        manufacturer: str,
        model_code: str,
        display_name: str,
        version_label: str,
        idempotency_key: str,
        request_fingerprint: str,
        created_at: datetime,
    ) -> RobotModelVersion:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT request_fingerprint, response
                  FROM registry.robot_model_command_receipts
                 WHERE organization_id = %s AND project_id = %s
                   AND operation = 'CREATE_MODEL_DRAFT' AND idempotency_key = %s
                """,
                (organization_id, project_id, idempotency_key),
            )
            receipt_raw = cursor.fetchone()
            if receipt_raw is not None:
                receipt = _row(cursor, receipt_raw)
                if str(receipt["request_fingerprint"]) != request_fingerprint:
                    raise ValueError("robot model idempotency key was reused")
                response = receipt["response"]
                decoded = json.loads(response) if isinstance(response, str) else response
                if not isinstance(decoded, Mapping):
                    raise RuntimeError("robot model command receipt is malformed")
                connection.commit()
                return RobotModelVersion.model_validate(decoded)

            cursor.execute(
                """
                SELECT 1
                  FROM registry.robot_models
                 WHERE organization_id = %s
                   AND lower(manufacturer) = lower(%s)
                   AND lower(model_code) = lower(%s)
                """,
                (organization_id, manufacturer, model_code),
            )
            if cursor.fetchone() is not None:
                raise ValueError("robot model identity already exists")

            draft = RobotModelVersion(
                id=version_id,
                robot_model_id=model_id,
                version_label=version_label,
                lifecycle="DRAFT",
                asset_availability="MISSING",
                publish_readiness="CONFIGURATION_REQUIRED",
                asset_manifest_hash=None,
                validation_input_hash=None,
                etag=f'"registry:{version_id}:1"',
                allowed_actions=("VIEW", "EDIT_ASSETS", "EDIT_MAPPING", "PREFLIGHT_PUBLISH"),
                blocked_reasons=(),
            )
            cursor.execute(
                """
                INSERT INTO registry.robot_models (
                    organization_id, model_id, manufacturer, model_code,
                    display_name, current_published_version_id, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, NULL, %s, %s)
                """,
                (
                    organization_id,
                    model_id,
                    manufacturer,
                    model_code,
                    display_name,
                    created_at,
                    created_at,
                ),
            )
            cursor.execute(
                """
                INSERT INTO registry.robot_model_versions (
                    organization_id, version_id, robot_model_id, version_label,
                    lifecycle, asset_availability, publish_readiness,
                    asset_manifest_hash, validation_input_hash, etag,
                    allowed_actions, blocked_reasons, revision, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, 'DRAFT', 'MISSING',
                          'CONFIGURATION_REQUIRED', NULL, NULL, %s,
                          %s::jsonb, '[]'::jsonb, 1, %s, %s)
                """,
                (
                    organization_id,
                    version_id,
                    model_id,
                    version_label,
                    draft.etag,
                    json.dumps(list(draft.allowed_actions)),
                    created_at,
                    created_at,
                ),
            )
            cursor.execute(
                """
                INSERT INTO registry.robot_model_command_receipts (
                    organization_id, project_id, version_id, operation, idempotency_key,
                    request_fingerprint, response, created_at
                ) VALUES (%s, %s, %s, 'CREATE_MODEL_DRAFT', %s, %s, %s::jsonb, %s)
                """,
                (
                    organization_id,
                    project_id,
                    version_id,
                    idempotency_key,
                    request_fingerprint,
                    json.dumps(draft.model_dump(mode="json")),
                    created_at,
                ),
            )
            connection.commit()
            return draft

    def create_robot_model_draft(
        self,
        *,
        organization_id: str,
        project_id: str,
        source_version_id: str,
        new_version_id: str,
        version_label: str,
        update_scope: RobotModelDraftScope,
        idempotency_key: str,
        request_fingerprint: str,
        created_at: datetime,
    ) -> RobotModelVersion:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT request_fingerprint, response
                  FROM registry.robot_model_command_receipts
                 WHERE organization_id = %s AND project_id = %s
                   AND version_id = %s AND operation = 'CREATE_DRAFT'
                   AND idempotency_key = %s
                """,
                (organization_id, project_id, source_version_id, idempotency_key),
            )
            receipt_raw = cursor.fetchone()
            if receipt_raw is not None:
                receipt = _row(cursor, receipt_raw)
                if str(receipt["request_fingerprint"]) != request_fingerprint:
                    raise ValueError("robot model draft idempotency key was reused")
                response = receipt["response"]
                decoded = json.loads(response) if isinstance(response, str) else response
                if not isinstance(decoded, Mapping):
                    raise RuntimeError("robot model draft command receipt is malformed")
                connection.commit()
                return RobotModelVersion.model_validate(decoded)

            cursor.execute(
                """
                SELECT version_id, robot_model_id, version_label, lifecycle, asset_availability,
                       publish_readiness, asset_manifest_hash, validation_input_hash, etag,
                       allowed_actions, blocked_reasons
                  FROM registry.robot_model_versions
                 WHERE organization_id = %s AND version_id = %s
                 FOR UPDATE
                """,
                (organization_id, source_version_id),
            )
            source_raw = cursor.fetchone()
            if source_raw is None:
                raise KeyError(source_version_id)
            source = _version(_row(cursor, source_raw))
            if source.lifecycle != "PUBLISHED":
                raise ValueError("robot model draft source is not published")
            cursor.execute(
                """
                SELECT 1
                  FROM registry.robot_model_versions
                 WHERE organization_id = %s AND robot_model_id = %s AND version_label = %s
                """,
                (organization_id, source.robot_model_id, version_label),
            )
            if cursor.fetchone() is not None:
                raise ValueError("robot model version label already exists")

            copy_assets = update_scope is RobotModelDraftScope.MAPPINGS
            draft = RobotModelVersion(
                id=new_version_id,
                robot_model_id=source.robot_model_id,
                version_label=version_label,
                lifecycle="DRAFT",
                asset_availability=source.asset_availability if copy_assets else "MISSING",
                publish_readiness=("MAPPING_REQUIRED" if copy_assets else "CONFIGURATION_REQUIRED"),
                asset_manifest_hash=source.asset_manifest_hash if copy_assets else None,
                validation_input_hash=source.validation_input_hash,
                etag=f'"registry:{new_version_id}:1"',
                allowed_actions=("VIEW", "EDIT_ASSETS", "EDIT_MAPPING", "PREFLIGHT_PUBLISH"),
                blocked_reasons=(),
            )
            cursor.execute(
                """
                INSERT INTO registry.robot_model_versions (
                    organization_id, version_id, robot_model_id, version_label,
                    lifecycle, asset_availability, publish_readiness,
                    asset_manifest_hash, validation_input_hash, etag,
                    allowed_actions, blocked_reasons, revision, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, 'DRAFT', %s, %s, %s, %s, %s,
                          %s::jsonb, '[]'::jsonb, 1, %s, %s)
                """,
                (
                    organization_id,
                    new_version_id,
                    source.robot_model_id,
                    version_label,
                    draft.asset_availability,
                    draft.publish_readiness,
                    draft.asset_manifest_hash,
                    draft.validation_input_hash,
                    draft.etag,
                    json.dumps(list(draft.allowed_actions)),
                    created_at,
                    created_at,
                ),
            )
            cursor.execute(
                """
                SELECT relative_path, role, media_type, size_bytes, sha256, object_key,
                       content
                  FROM registry.robot_model_assets
                 WHERE organization_id = %s AND project_id = %s AND version_id = %s
                   AND (%s OR role NOT IN ('URDF', 'CONFIG'))
                 ORDER BY relative_path
                """,
                (organization_id, project_id, source_version_id, copy_assets),
            )
            copied_assets = [_row(cursor, asset_raw) for asset_raw in cursor.fetchall()]
            for asset in copied_assets:
                cursor.execute(
                    """
                    INSERT INTO registry.robot_model_assets (
                        organization_id, project_id, asset_id, version_id, relative_path,
                        role, media_type, size_bytes, sha256, object_key, content, created_at
                    ) VALUES (%s, %s, %s::uuid, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        organization_id,
                        project_id,
                        str(uuid4()),
                        new_version_id,
                        str(asset["relative_path"]),
                        str(asset["role"]),
                        str(asset["media_type"]),
                        int(cast(int | str, asset["size_bytes"])),
                        str(asset["sha256"]),
                        str(asset["object_key"]),
                        asset["content"],
                        created_at,
                    ),
                )
            cursor.execute(
                """
                INSERT INTO registry.robot_model_joint_mappings (
                    organization_id, project_id, version_id, source_joint_name,
                    target_joint_name, direction, created_at
                )
                SELECT organization_id, project_id, %s, source_joint_name,
                       target_joint_name, direction, %s
                  FROM registry.robot_model_joint_mappings
                 WHERE organization_id = %s AND project_id = %s AND version_id = %s
                """,
                (
                    new_version_id,
                    created_at,
                    organization_id,
                    project_id,
                    source_version_id,
                ),
            )
            cursor.execute(
                """
                INSERT INTO registry.robot_model_command_receipts (
                    organization_id, project_id, version_id, operation, idempotency_key,
                    request_fingerprint, response, created_at
                ) VALUES (%s, %s, %s, 'CREATE_DRAFT', %s, %s, %s::jsonb, %s)
                """,
                (
                    organization_id,
                    project_id,
                    source_version_id,
                    idempotency_key,
                    request_fingerprint,
                    json.dumps(draft.model_dump(mode="json")),
                    created_at,
                ),
            )
            connection.commit()
            return draft

    def list_robot_models(
        self, *, organization_id: str, project_id: str, query: str | None
    ) -> tuple[RobotModelSummary, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT model.model_id, model.manufacturer, model.model_code,
                       model.display_name, model.current_published_version_id
                FROM registry.robot_models model
                JOIN registry.organization_projects membership
                  ON membership.organization_id = model.organization_id
                 WHERE model.organization_id = %s
                   AND membership.project_id = %s
                   AND (
                       %s::text IS NULL
                       OR model.display_name ILIKE '%%' || %s || '%%'
                       OR model.model_code ILIKE '%%' || %s || '%%'
                       OR model.manufacturer ILIKE '%%' || %s || '%%'
                   )
                 ORDER BY lower(model.display_name), model.model_id
                """,
                (organization_id, project_id, query, query, query, query),
            )
            return tuple(
                RobotModelSummary(
                    id=str(row["model_id"]),
                    manufacturer=str(row["manufacturer"]),
                    model_code=str(row["model_code"]),
                    display_name=str(row["display_name"]),
                    current_published_version_id=(
                        None
                        if row["current_published_version_id"] is None
                        else str(row["current_published_version_id"])
                    ),
                )
                for raw in cursor.fetchall()
                for row in (_row(cursor, raw),)
            )

    def get_robot_model_version(
        self, *, organization_id: str, project_id: str, version_id: str
    ) -> RobotModelVersion | None:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT version_id, robot_model_id, version_label, lifecycle, asset_availability,
                       publish_readiness, asset_manifest_hash, validation_input_hash, etag,
                       allowed_actions, blocked_reasons
                  FROM registry.robot_model_versions version
                  JOIN registry.organization_projects membership
                    ON membership.organization_id = version.organization_id
                 WHERE version.organization_id = %s
                   AND membership.project_id = %s
                   AND version.version_id = %s
                """,
                (organization_id, project_id, version_id),
            )
            raw = cursor.fetchone()
            return None if raw is None else _version(_row(cursor, raw))

    def list_robot_model_joint_mappings(
        self, *, organization_id: str, project_id: str, version_id: str
    ) -> tuple[RobotModelJointMapping, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT source_joint_name, target_joint_name, direction
                  FROM registry.robot_model_joint_mappings
                 WHERE organization_id = %s AND project_id = %s AND version_id = %s
                 ORDER BY source_joint_name
                """,
                (organization_id, project_id, version_id),
            )
            return tuple(
                RobotModelJointMapping(
                    source_joint_name=str(row["source_joint_name"]),
                    target_joint_name=str(row["target_joint_name"]),
                    direction=str(row["direction"]),
                )
                for raw in cursor.fetchall()
                for row in (_row(cursor, raw),)
            )

    def replace_robot_model_joint_mappings(
        self,
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        expected_etag: str,
        idempotency_key: str,
        request_fingerprint: str,
        mappings: tuple[RobotModelJointMapping, ...],
        mapping_hash: str,
        updated_at: datetime,
    ) -> RobotModelVersion:
        with self._db() as (connection, cursor):
            cursor.execute(
                """
                SELECT lifecycle, asset_availability, etag
                  FROM registry.robot_model_versions
                 WHERE organization_id = %s AND version_id = %s
                 FOR UPDATE
                """,
                (organization_id, version_id),
            )
            raw = cursor.fetchone()
            if raw is None:
                raise KeyError(version_id)
            version_row = _row(cursor, raw)
            cursor.execute(
                """
                SELECT request_fingerprint, response
                  FROM registry.robot_model_command_receipts
                 WHERE organization_id = %s AND project_id = %s AND version_id = %s
                   AND operation = 'REPLACE_JOINT_MAPPINGS' AND idempotency_key = %s
                 FOR UPDATE
                """,
                (organization_id, project_id, version_id, idempotency_key),
            )
            raw_receipt = cursor.fetchone()
            if raw_receipt is not None:
                receipt = _row(cursor, raw_receipt)
                if str(receipt["request_fingerprint"]) != request_fingerprint:
                    raise ValueError("joint mapping idempotency key was reused")
                response = receipt["response"]
                decoded = json.loads(response) if isinstance(response, str) else response
                if not isinstance(decoded, Mapping):
                    raise RuntimeError("joint mapping command receipt is malformed")
                connection.commit()
                return RobotModelVersion.model_validate(decoded)
            if str(version_row["etag"]) != expected_etag:
                raise ValueError("robot model version etag does not match")
            if str(version_row["lifecycle"]) != "DRAFT":
                raise ValueError("robot model version is immutable")
            cursor.execute(
                """
                DELETE FROM registry.robot_model_joint_mappings
                 WHERE organization_id = %s AND project_id = %s AND version_id = %s
                """,
                (organization_id, project_id, version_id),
            )
            for mapping in mappings:
                cursor.execute(
                    """
                    INSERT INTO registry.robot_model_joint_mappings (
                        organization_id, project_id, version_id, source_joint_name,
                        target_joint_name, direction, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        organization_id,
                        project_id,
                        version_id,
                        mapping.source_joint_name,
                        mapping.target_joint_name,
                        mapping.direction.value,
                        updated_at,
                    ),
                )
            readiness = (
                "SAMPLE_VALIDATION_REQUIRED"
                if str(version_row["asset_availability"]) == "AVAILABLE"
                else "CONFIGURATION_REQUIRED"
            )
            cursor.execute(
                """
                UPDATE registry.robot_model_versions
                   SET validation_input_hash = %s, publish_readiness = %s,
                       revision = revision + 1,
                       etag = '"registry:' || version_id || ':' || (revision + 1)::text || '"',
                       updated_at = %s
                 WHERE organization_id = %s AND version_id = %s
                """,
                (mapping_hash, readiness, updated_at, organization_id, version_id),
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
            result = cursor.fetchone()
            if result is None:
                raise KeyError(version_id)
            updated = _version(_row(cursor, result))
            cursor.execute(
                """
                INSERT INTO registry.robot_model_command_receipts (
                    organization_id, project_id, version_id, operation, idempotency_key,
                    request_fingerprint, response, created_at
                ) VALUES (%s, %s, %s, 'REPLACE_JOINT_MAPPINGS', %s, %s, %s::jsonb, %s)
                """,
                (
                    organization_id,
                    project_id,
                    version_id,
                    idempotency_key,
                    request_fingerprint,
                    json.dumps(updated.model_dump(mode="json")),
                    updated_at,
                ),
            )
            connection.commit()
            return updated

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
