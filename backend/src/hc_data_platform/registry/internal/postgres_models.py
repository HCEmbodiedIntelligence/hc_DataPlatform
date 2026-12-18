"""PostgreSQL model, version, and joint-mapping operations for PostgresRegistryRepository."""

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
from .postgres_models_publish import _PostgresRegistryPublishMixin
from .repository_contracts import (
    ConnectionFactory,
    DbApiConnection,
    DbApiCursor,
    _row,
    _version,
)


class _PostgresRegistryModelsMixin(_PostgresRegistryPublishMixin):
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
