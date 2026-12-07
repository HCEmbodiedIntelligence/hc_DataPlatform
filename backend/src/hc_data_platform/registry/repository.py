"""Registry persistence ports and implementations for P14 robot-model reads."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, cast
from uuid import uuid4

from .models import (
    BlockedReason,
    RobotAssetRole,
    RobotAssetUploadStatus,
    RobotModelAsset,
    RobotModelAssetUploadFile,
    RobotModelAssetUploadSession,
    RobotModelDraftScope,
    RobotModelJointMapping,
    RobotModelPublishCheck,
    RobotModelSummary,
    RobotModelVersion,
)


@dataclass(frozen=True, slots=True)
class RegistryAuditEvent:
    organization_id: str
    project_id: str
    actor_id: str
    action: str
    resource_type: str
    resource_id: str
    request_id: str
    outcome: str
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class RobotModelAssetUploadFileRecord:
    relative_path: str
    role: RobotAssetRole
    media_type: str
    size_bytes: int
    sha256: str
    object_key: str
    multipart_upload_id: str
    status: RobotAssetUploadStatus
    completed_etag: str | None
    completed_at: datetime | None


@dataclass(frozen=True, slots=True)
class RobotModelAssetUploadRecord:
    organization_id: str
    project_id: str
    upload_id: str
    version_id: str
    idempotency_key: str
    request_fingerprint: str
    status: RobotAssetUploadStatus
    files: tuple[RobotModelAssetUploadFileRecord, ...]
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None

    def public(self, *, part_size_bytes: int) -> RobotModelAssetUploadSession:
        return RobotModelAssetUploadSession(
            upload_id=self.upload_id,
            version_id=self.version_id,
            status=self.status,
            files=tuple(
                RobotModelAssetUploadFile(
                    relative_path=item.relative_path,
                    role=item.role,
                    media_type=item.media_type,
                    size_bytes=item.size_bytes,
                    sha256=item.sha256,
                    status=item.status,
                    part_size_bytes=part_size_bytes,
                    total_parts=(item.size_bytes + part_size_bytes - 1) // part_size_bytes,
                )
                for item in self.files
            ),
            created_at=self.created_at,
            updated_at=self.updated_at,
            completed_at=self.completed_at,
        )


@dataclass(frozen=True, slots=True)
class RobotModelImportCleanup:
    """Storage objects owned exclusively by a discarded import attempt."""

    files: tuple[RobotModelAssetUploadFileRecord, ...]


@dataclass(frozen=True, slots=True)
class RobotModelPublishPreflightRecord:
    organization_id: str
    project_id: str
    preflight_id: str
    version_id: str
    idempotency_key: str
    request_fingerprint: str
    expected_etag: str
    asset_manifest_hash: str | None
    mapping_hash: str | None
    allowed: bool
    status: str
    token_hash: str
    checks: tuple[RobotModelPublishCheck, ...]
    expires_at: datetime
    created_at: datetime
    consumed_at: datetime | None


class RegistryRepository(Protocol):
    def has_organization_project(self, *, organization_id: str, project_id: str) -> bool: ...

    def list_robot_models(
        self, *, organization_id: str, project_id: str, query: str | None
    ) -> tuple[RobotModelSummary, ...]: ...

    def get_robot_model_version(
        self, *, organization_id: str, project_id: str, version_id: str
    ) -> RobotModelVersion | None: ...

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
    ) -> RobotModelVersion: ...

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
    ) -> RobotModelVersion: ...

    def find_asset_upload_by_idempotency(
        self,
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        idempotency_key: str,
    ) -> RobotModelAssetUploadRecord | None: ...

    def create_asset_upload(self, record: RobotModelAssetUploadRecord) -> None: ...

    def get_asset_upload(
        self, *, organization_id: str, project_id: str, upload_id: str
    ) -> RobotModelAssetUploadRecord | None: ...

    def complete_asset_upload_file(
        self,
        *,
        organization_id: str,
        project_id: str,
        upload_id: str,
        relative_path: str,
        completed_etag: str,
        completed_at: datetime,
        asset: RobotModelAsset,
        content: bytes,
    ) -> RobotModelAssetUploadRecord: ...

    def list_robot_model_assets(
        self, *, organization_id: str, project_id: str, version_id: str
    ) -> tuple[RobotModelAsset, ...]: ...

    def get_robot_model_asset(
        self, *, organization_id: str, project_id: str, asset_id: str, include_content: bool = True
    ) -> tuple[str, RobotModelAsset, bytes | None] | None: ...

    def store_robot_model_asset_content(
        self,
        *,
        organization_id: str,
        project_id: str,
        asset_id: str,
        content: bytes,
    ) -> None: ...

    def finalize_asset_upload(
        self,
        *,
        organization_id: str,
        project_id: str,
        upload_id: str,
        asset_manifest_hash: str,
        updated_at: datetime,
    ) -> RobotModelAssetUploadRecord: ...

    def list_robot_model_joint_mappings(
        self, *, organization_id: str, project_id: str, version_id: str
    ) -> tuple[RobotModelJointMapping, ...]: ...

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
    ) -> RobotModelVersion: ...

    def find_publish_preflight_by_idempotency(
        self,
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        idempotency_key: str,
    ) -> RobotModelPublishPreflightRecord | None: ...

    def create_publish_preflight(self, record: RobotModelPublishPreflightRecord) -> None: ...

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
    ) -> RobotModelVersion: ...

    def delete_robot_model(
        self, *, organization_id: str, project_id: str, model_id: str
    ) -> RobotModelImportCleanup: ...

    def discard_robot_model_import(
        self,
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        fallback_version_id: str | None,
    ) -> RobotModelImportCleanup | None: ...

    def append_audit(self, event: RegistryAuditEvent) -> None: ...


class DbApiCursor(Protocol):
    description: Sequence[Sequence[Any]] | None

    def execute(self, query: str, params: Sequence[object] = ()) -> object: ...

    def fetchone(self) -> object | None: ...

    def fetchall(self) -> Sequence[object]: ...

    def close(self) -> None: ...


class DbApiConnection(Protocol):
    def cursor(self) -> DbApiCursor: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def close(self) -> None: ...


ConnectionFactory = Callable[[], DbApiConnection]


def _row(cursor: DbApiCursor, raw: object) -> dict[str, object]:
    if isinstance(raw, Mapping):
        return {str(key): value for key, value in raw.items()}
    if cursor.description is None:
        raise RuntimeError("database cursor did not describe its result columns")
    names = (str(column[0]) for column in cursor.description)
    values = cast(Sequence[object], raw)
    return dict(zip(names, values, strict=True))


def _blocked_reasons(value: object) -> tuple[BlockedReason, ...]:
    decoded = json.loads(value) if isinstance(value, str) else value
    if not isinstance(decoded, list):
        return ()
    return tuple(BlockedReason.model_validate(item) for item in decoded)


def _version(row: Mapping[str, object]) -> RobotModelVersion:
    allowed_actions = row.get("allowed_actions")
    actions = tuple(allowed_actions) if isinstance(allowed_actions, list | tuple) else ()
    return RobotModelVersion(
        id=str(row["version_id"]),
        robot_model_id=str(row["robot_model_id"]),
        version_label=str(row["version_label"]),
        lifecycle=str(row["lifecycle"]),
        asset_availability=str(row["asset_availability"]),
        publish_readiness=str(row["publish_readiness"]),
        asset_manifest_hash=(
            None if row.get("asset_manifest_hash") is None else str(row["asset_manifest_hash"])
        ),
        validation_input_hash=(
            None if row.get("validation_input_hash") is None else str(row["validation_input_hash"])
        ),
        etag=str(row["etag"]),
        allowed_actions=tuple(str(item) for item in actions),
        blocked_reasons=_blocked_reasons(row.get("blocked_reasons", [])),
    )


def _asset_upload_file(row: Mapping[str, object]) -> RobotModelAssetUploadFileRecord:
    return RobotModelAssetUploadFileRecord(
        relative_path=str(row["relative_path"]),
        role=RobotAssetRole(str(row["role"])),
        media_type=str(row["media_type"]),
        size_bytes=int(cast(int | str, row["expected_size"])),
        sha256=str(row["expected_sha256"]),
        object_key=str(row["object_key"]),
        multipart_upload_id=str(row["multipart_upload_id"]),
        status=RobotAssetUploadStatus(str(row["status"])),
        completed_etag=(None if row.get("completed_etag") is None else str(row["completed_etag"])),
        completed_at=cast(datetime | None, row.get("completed_at")),
    )


def _asset(row: Mapping[str, object]) -> RobotModelAsset:
    return RobotModelAsset(
        asset_id=str(row["asset_id"]),
        relative_path=str(row["relative_path"]),
        role=RobotAssetRole(str(row["role"])),
        media_type=str(row["media_type"]),
        size_bytes=int(cast(int | str, row["size_bytes"])),
        sha256=str(row["sha256"]),
        created_at=cast(datetime, row["created_at"]),
    )


def _joint_mapping_hash(mappings: tuple[RobotModelJointMapping, ...]) -> str:
    encoded = json.dumps(
        [
            item.model_dump(mode="json")
            for item in sorted(mappings, key=lambda candidate: candidate.source_joint_name)
        ],
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _publish_preflight(row: Mapping[str, object]) -> RobotModelPublishPreflightRecord:
    raw_checks = row["checks"]
    checks = json.loads(raw_checks) if isinstance(raw_checks, str) else raw_checks
    if not isinstance(checks, list):
        raise RuntimeError("publish preflight checks are malformed")
    return RobotModelPublishPreflightRecord(
        organization_id=str(row["organization_id"]),
        project_id=str(row["project_id"]),
        preflight_id=str(row["preflight_id"]),
        version_id=str(row["version_id"]),
        idempotency_key=str(row["idempotency_key"]),
        request_fingerprint=str(row["request_fingerprint"]),
        expected_etag=str(row["expected_etag"]),
        asset_manifest_hash=(
            None if row["asset_manifest_hash"] is None else str(row["asset_manifest_hash"])
        ),
        mapping_hash=None if row["mapping_hash"] is None else str(row["mapping_hash"]),
        allowed=bool(row["allowed"]),
        status=str(row["status"]),
        token_hash=str(row["token_hash"]),
        checks=tuple(RobotModelPublishCheck.model_validate(item) for item in checks),
        expires_at=cast(datetime, row["expires_at"]),
        created_at=cast(datetime, row["created_at"]),
        consumed_at=cast(datetime | None, row["consumed_at"]),
    )


class PostgresRegistryRepository:
    """RLS-compatible PostgreSQL repository for P14 registry reads and audit facts."""

    def __init__(
        self,
        connection_factory: ConnectionFactory,
        *,
        binding_usage: Callable[[Any, str, str], bool],
    ) -> None:
        self._connection_factory = connection_factory
        self._binding_usage = binding_usage

    def has_organization_project(self, *, organization_id: str, project_id: str) -> bool:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            cursor.execute(
                """
                SELECT 1
                  FROM registry.organization_projects
                 WHERE organization_id = %s AND project_id = %s
                """,
                (organization_id, project_id),
            )
            return cursor.fetchone() is not None
        finally:
            cursor.close()
            connection.close()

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
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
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
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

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
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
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
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def list_robot_models(
        self, *, organization_id: str, project_id: str, query: str | None
    ) -> tuple[RobotModelSummary, ...]:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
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
        finally:
            cursor.close()
            connection.close()

    def get_robot_model_version(
        self, *, organization_id: str, project_id: str, version_id: str
    ) -> RobotModelVersion | None:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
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
        finally:
            cursor.close()
            connection.close()

    def find_asset_upload_by_idempotency(
        self,
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        idempotency_key: str,
    ) -> RobotModelAssetUploadRecord | None:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            cursor.execute(
                """
                SELECT upload_id
                  FROM registry.robot_model_asset_uploads
                 WHERE organization_id = %s AND project_id = %s AND version_id = %s
                   AND idempotency_key = %s
                """,
                (organization_id, project_id, version_id, idempotency_key),
            )
            raw = cursor.fetchone()
            return (
                None
                if raw is None
                else self._get_asset_upload(
                    cursor,
                    organization_id,
                    project_id,
                    str(cast(Sequence[object], raw)[0]),
                )
            )
        finally:
            cursor.close()
            connection.close()

    def create_asset_upload(self, record: RobotModelAssetUploadRecord) -> None:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO registry.robot_model_asset_uploads (
                    organization_id, project_id, upload_id, version_id, idempotency_key,
                    request_fingerprint, status, created_at, updated_at, completed_at
                ) VALUES (%s, %s, %s::uuid, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    record.organization_id,
                    record.project_id,
                    record.upload_id,
                    record.version_id,
                    record.idempotency_key,
                    record.request_fingerprint,
                    record.status.value,
                    record.created_at,
                    record.updated_at,
                    record.completed_at,
                ),
            )
            for item in record.files:
                cursor.execute(
                    """
                    INSERT INTO registry.robot_model_asset_upload_files (
                        organization_id, project_id, upload_id, relative_path, role, media_type,
                        expected_size, expected_sha256, object_key, multipart_upload_id, status,
                        completed_etag, completed_at
                    ) VALUES (%s, %s, %s::uuid, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        record.organization_id,
                        record.project_id,
                        record.upload_id,
                        item.relative_path,
                        item.role.value,
                        item.media_type,
                        item.size_bytes,
                        item.sha256,
                        item.object_key,
                        item.multipart_upload_id,
                        item.status.value,
                        item.completed_etag,
                        item.completed_at,
                    ),
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def get_asset_upload(
        self, *, organization_id: str, project_id: str, upload_id: str
    ) -> RobotModelAssetUploadRecord | None:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            return self._get_asset_upload(cursor, organization_id, project_id, upload_id)
        finally:
            cursor.close()
            connection.close()

    def complete_asset_upload_file(
        self,
        *,
        organization_id: str,
        project_id: str,
        upload_id: str,
        relative_path: str,
        completed_etag: str,
        completed_at: datetime,
        asset: RobotModelAsset,
        content: bytes,
    ) -> RobotModelAssetUploadRecord:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            cursor.execute(
                """
                SELECT status, role, media_type, expected_size, expected_sha256, object_key
                  FROM registry.robot_model_asset_upload_files
                 WHERE organization_id = %s AND project_id = %s AND upload_id = %s::uuid
                   AND relative_path = %s
                 FOR UPDATE
                """,
                (organization_id, project_id, upload_id, relative_path),
            )
            raw = cursor.fetchone()
            if raw is None:
                raise KeyError(relative_path)
            file_row = _row(cursor, raw)
            if str(file_row["status"]) != RobotAssetUploadStatus.COMPLETED.value:
                cursor.execute(
                    """
                    SELECT version_id
                      FROM registry.robot_model_asset_uploads
                     WHERE organization_id = %s AND project_id = %s AND upload_id = %s::uuid
                     FOR UPDATE
                    """,
                    (organization_id, project_id, upload_id),
                )
                parent = cursor.fetchone()
                if parent is None:
                    raise KeyError(upload_id)
                version_id = str(cast(Sequence[object], parent)[0])
                cursor.execute(
                    """
                    INSERT INTO registry.robot_model_assets (
                        organization_id, project_id, asset_id, version_id, relative_path, role,
                        media_type, size_bytes, sha256, object_key, content, created_at
                    ) VALUES (%s, %s, %s::uuid, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (organization_id, version_id, relative_path)
                    DO UPDATE SET
                        project_id = EXCLUDED.project_id,
                        asset_id = EXCLUDED.asset_id,
                        role = EXCLUDED.role,
                        media_type = EXCLUDED.media_type,
                        size_bytes = EXCLUDED.size_bytes,
                        sha256 = EXCLUDED.sha256,
                        object_key = EXCLUDED.object_key,
                        content = EXCLUDED.content,
                        created_at = EXCLUDED.created_at
                    """,
                    (
                        organization_id,
                        project_id,
                        asset.asset_id,
                        version_id,
                        relative_path,
                        asset.role.value,
                        asset.media_type,
                        asset.size_bytes,
                        asset.sha256,
                        str(file_row["object_key"]),
                        content,
                        asset.created_at,
                    ),
                )
                cursor.execute(
                    """
                    UPDATE registry.robot_model_asset_upload_files
                       SET status = 'COMPLETED', completed_etag = %s, completed_at = %s
                     WHERE organization_id = %s AND project_id = %s AND upload_id = %s::uuid
                       AND relative_path = %s
                    """,
                    (
                        completed_etag,
                        completed_at,
                        organization_id,
                        project_id,
                        upload_id,
                        relative_path,
                    ),
                )
                cursor.execute(
                    """
                    UPDATE registry.robot_model_asset_uploads
                       SET updated_at = %s
                     WHERE organization_id = %s AND project_id = %s AND upload_id = %s::uuid
                    """,
                    (completed_at, organization_id, project_id, upload_id),
                )
            result = self._get_asset_upload(cursor, organization_id, project_id, upload_id)
            if result is None:
                raise KeyError(upload_id)
            connection.commit()
            return result
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def list_robot_model_assets(
        self, *, organization_id: str, project_id: str, version_id: str
    ) -> tuple[RobotModelAsset, ...]:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            cursor.execute(
                """
                SELECT asset_id, relative_path, role, media_type, size_bytes, sha256, created_at
                  FROM registry.robot_model_assets
                 WHERE organization_id = %s AND project_id = %s AND version_id = %s
                 ORDER BY relative_path, asset_id
                """,
                (organization_id, project_id, version_id),
            )
            return tuple(_asset(_row(cursor, raw)) for raw in cursor.fetchall())
        finally:
            cursor.close()
            connection.close()

    def get_robot_model_asset(
        self, *, organization_id: str, project_id: str, asset_id: str, include_content: bool = True
    ) -> tuple[str, RobotModelAsset, bytes | None] | None:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            cursor.execute(
                f"""
                SELECT asset_id, relative_path, role, media_type, size_bytes, sha256, created_at,
                       object_key, {"content" if include_content else "NULL::bytea AS content"}
                  FROM registry.robot_model_assets
                 WHERE organization_id = %s AND project_id = %s AND asset_id = %s::uuid
                """,
                (organization_id, project_id, asset_id),
            )
            raw = cursor.fetchone()
            if raw is None:
                return None
            row = _row(cursor, raw)
            raw_content = row["content"]
            content = None if raw_content is None else bytes(cast(bytes | memoryview, raw_content))
            return str(row["object_key"]), _asset(row), content
        finally:
            cursor.close()
            connection.close()

    def store_robot_model_asset_content(
        self,
        *,
        organization_id: str,
        project_id: str,
        asset_id: str,
        content: bytes,
    ) -> None:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            cursor.execute(
                """
                UPDATE registry.robot_model_assets
                   SET content = %s
                 WHERE organization_id = %s AND project_id = %s AND asset_id = %s::uuid
                   AND size_bytes = octet_length(%s)
                 RETURNING asset_id
                """,
                (content, organization_id, project_id, asset_id, content),
            )
            if cursor.fetchone() is None:
                raise KeyError(asset_id)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def list_robot_model_joint_mappings(
        self, *, organization_id: str, project_id: str, version_id: str
    ) -> tuple[RobotModelJointMapping, ...]:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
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
        finally:
            cursor.close()
            connection.close()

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
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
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
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def find_publish_preflight_by_idempotency(
        self,
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        idempotency_key: str,
    ) -> RobotModelPublishPreflightRecord | None:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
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
        finally:
            cursor.close()
            connection.close()

    def create_publish_preflight(self, record: RobotModelPublishPreflightRecord) -> None:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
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
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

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

        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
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
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def finalize_asset_upload(
        self,
        *,
        organization_id: str,
        project_id: str,
        upload_id: str,
        asset_manifest_hash: str,
        updated_at: datetime,
    ) -> RobotModelAssetUploadRecord:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            cursor.execute(
                """
                SELECT version_id
                  FROM registry.robot_model_asset_uploads
                 WHERE organization_id = %s AND project_id = %s AND upload_id = %s::uuid
                 FOR UPDATE
                """,
                (organization_id, project_id, upload_id),
            )
            raw = cursor.fetchone()
            if raw is None:
                raise KeyError(upload_id)
            version_id = str(cast(Sequence[object], raw)[0])
            cursor.execute(
                """
                SELECT count(*)
                  FROM registry.robot_model_asset_upload_files
                 WHERE organization_id = %s AND project_id = %s AND upload_id = %s::uuid
                   AND status <> 'COMPLETED'
                """,
                (organization_id, project_id, upload_id),
            )
            incomplete = cursor.fetchone()
            incomplete_count = (
                None
                if incomplete is None
                else int(cast(int | str, cast(Sequence[object], incomplete)[0]))
            )
            if incomplete_count != 0:
                raise ValueError("asset upload is not complete")
            cursor.execute(
                """
                UPDATE registry.robot_model_asset_uploads
                   SET status = 'COMPLETED', updated_at = %s, completed_at = %s
                 WHERE organization_id = %s AND project_id = %s AND upload_id = %s::uuid
                """,
                (updated_at, updated_at, organization_id, project_id, upload_id),
            )
            cursor.execute(
                """
                UPDATE registry.robot_model_versions
                   SET asset_availability = 'AVAILABLE', asset_manifest_hash = %s,
                       revision = revision + 1,
                       etag = '"registry:' || version_id || ':' || (revision + 1)::text || '"',
                       updated_at = %s
                 WHERE organization_id = %s AND version_id = %s AND lifecycle = 'DRAFT'
                 RETURNING version_id
                """,
                (asset_manifest_hash, updated_at, organization_id, version_id),
            )
            if cursor.fetchone() is None:
                raise ValueError("robot model version cannot accept asset changes")
            result = self._get_asset_upload(cursor, organization_id, project_id, upload_id)
            if result is None:
                raise KeyError(upload_id)
            connection.commit()
            return result
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def delete_robot_model(
        self, *, organization_id: str, project_id: str, model_id: str
    ) -> RobotModelImportCleanup:
        connection = self._connection_factory()
        cursor = connection.cursor()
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
        finally:
            cursor.close()
            connection.close()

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
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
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
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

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

    @staticmethod
    def _get_asset_upload(
        cursor: DbApiCursor,
        organization_id: str,
        project_id: str,
        upload_id: str,
    ) -> RobotModelAssetUploadRecord | None:
        cursor.execute(
            """
            SELECT upload_id, version_id, idempotency_key, request_fingerprint, status,
                   created_at, updated_at, completed_at
              FROM registry.robot_model_asset_uploads
             WHERE organization_id = %s AND project_id = %s AND upload_id = %s::uuid
            """,
            (organization_id, project_id, upload_id),
        )
        raw = cursor.fetchone()
        if raw is None:
            return None
        parent = _row(cursor, raw)
        cursor.execute(
            """
            SELECT relative_path, role, media_type, expected_size, expected_sha256, object_key,
                   multipart_upload_id, status, completed_etag, completed_at
              FROM registry.robot_model_asset_upload_files
             WHERE organization_id = %s AND project_id = %s AND upload_id = %s::uuid
             ORDER BY relative_path
            """,
            (organization_id, project_id, upload_id),
        )
        return RobotModelAssetUploadRecord(
            organization_id=organization_id,
            project_id=project_id,
            upload_id=str(parent["upload_id"]),
            version_id=str(parent["version_id"]),
            idempotency_key=str(parent["idempotency_key"]),
            request_fingerprint=str(parent["request_fingerprint"]),
            status=RobotAssetUploadStatus(str(parent["status"])),
            files=tuple(_asset_upload_file(_row(cursor, item)) for item in cursor.fetchall()),
            created_at=cast(datetime, parent["created_at"]),
            updated_at=cast(datetime, parent["updated_at"]),
            completed_at=cast(datetime | None, parent["completed_at"]),
        )

    def append_audit(self, event: RegistryAuditEvent) -> None:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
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
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()
