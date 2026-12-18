"""PostgreSQL asset upload, download, and cleanup operations for PostgresRegistryRepository."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import cast

from ..models import (
    RobotAssetUploadStatus,
    RobotModelAsset,
)
from .repository_contracts import (
    ConnectionFactory,
    DbApiConnection,
    DbApiCursor,
    RobotModelAssetUploadRecord,
    _asset,
    _asset_upload_file,
    _row,
)


class _PostgresRegistryAssetsMixin:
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

    def find_asset_upload_by_idempotency(
        self,
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        idempotency_key: str,
    ) -> RobotModelAssetUploadRecord | None:
        with self._db() as (_, cursor):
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

    def create_asset_upload(self, record: RobotModelAssetUploadRecord) -> None:
        with self._db() as (connection, cursor):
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

    def get_asset_upload(
        self, *, organization_id: str, project_id: str, upload_id: str
    ) -> RobotModelAssetUploadRecord | None:
        with self._db() as (_, cursor):
            return self._get_asset_upload(cursor, organization_id, project_id, upload_id)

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
        with self._db() as (connection, cursor):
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

    def list_robot_model_assets(
        self, *, organization_id: str, project_id: str, version_id: str
    ) -> tuple[RobotModelAsset, ...]:
        with self._db() as (_, cursor):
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

    def get_robot_model_asset(
        self, *, organization_id: str, project_id: str, asset_id: str, include_content: bool = True
    ) -> tuple[str, RobotModelAsset, bytes | None] | None:
        with self._db() as (_, cursor):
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

    def store_robot_model_asset_content(
        self,
        *,
        organization_id: str,
        project_id: str,
        asset_id: str,
        content: bytes,
    ) -> None:
        with self._db() as (connection, cursor):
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

    def finalize_asset_upload(
        self,
        *,
        organization_id: str,
        project_id: str,
        upload_id: str,
        asset_manifest_hash: str,
        updated_at: datetime,
    ) -> RobotModelAssetUploadRecord:
        with self._db() as (connection, cursor):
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
