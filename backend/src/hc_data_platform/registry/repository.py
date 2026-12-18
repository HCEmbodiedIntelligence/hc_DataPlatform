"""Registry persistence ports and implementations for P14 robot-model reads."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, cast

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


from .internal.postgres_assets import _PostgresRegistryAssetsMixin
from .internal.postgres_models import _PostgresRegistryModelsMixin


class PostgresRegistryRepository(_PostgresRegistryModelsMixin, _PostgresRegistryAssetsMixin):
    """RLS-compatible PostgreSQL repository for P14 registry reads and audit facts."""

    def __init__(
        self,
        connection_factory: ConnectionFactory,
        *,
        binding_usage: Callable[[Any, str, str], bool],
    ) -> None:
        self._connection_factory = connection_factory
        self._binding_usage = binding_usage
