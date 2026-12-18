"""PostgreSQL tag-schema versioning and resolution methods for PostgresAnnotationRepository."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from typing import cast

from ..models import (
    AnnotationTaskKind,
    TagSchemaDocument,
    TagSchemaStatus,
    TagSchemaTarget,
    TagSchemaVersion,
)
from .postgres_contracts import (
    ConnectionFactory,
    DbApiConnection,
    DbApiCursor,
    _as_int,
    _as_json,
    _row,
    _rows,
    require_repository_scope,
)


class _PostgresAnnotationSchemasMixin:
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

    def create_tag_schema_version(self, schema: TagSchemaVersion) -> TagSchemaVersion:
        with self._db() as (connection, cursor):
            require_repository_scope(cursor, project_id=schema.project_id, region_code=None)
            cursor.execute(
                """
                INSERT INTO annotation.tag_schema_versions (
                    schema_id, version, project_id, name, status, document,
                    compatible_targets, content_hash, created_by, created_at,
                    published_by, published_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb,
                    %s, %s, %s, %s, %s
                )
                ON CONFLICT DO NOTHING
                """,
                (
                    schema.schema_id,
                    schema.version,
                    schema.project_id,
                    schema.name,
                    schema.status.value,
                    json.dumps(schema.document.model_dump(mode="json")),
                    json.dumps(
                        [target.model_dump(mode="json") for target in schema.compatible_targets]
                    ),
                    schema.content_hash,
                    schema.created_by,
                    schema.created_at,
                    schema.published_by,
                    schema.published_at,
                ),
            )
            connection.commit()

        existing = self.get_tag_schema_version(schema_id=schema.schema_id, version=schema.version)
        if existing is None:
            raise RuntimeError("PostgreSQL did not return the Tag Schema version")
        return existing

    def get_tag_schema_version(self, *, schema_id: str, version: int) -> TagSchemaVersion | None:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT schema_id, version, project_id, name, status, document,
                       compatible_targets, content_hash, created_by, created_at,
                       published_by, published_at
                FROM annotation.tag_schema_versions
                WHERE schema_id = %s AND version = %s
                  AND project_id = NULLIF(current_setting('app.project_id', true), '')
                  AND organization_id = NULLIF(
                      current_setting('app.organization_id', true), ''
                  )
                """,
                (schema_id, version),
            )
            raw = cursor.fetchone()
            return None if raw is None else self._schema_from_row(_row(cursor, raw))

    def list_tag_schema_versions(
        self, *, project_id: str, schema_id: str
    ) -> tuple[TagSchemaVersion, ...]:
        with self._db() as (_, cursor):
            cursor.execute(
                """
                SELECT schema_id, version, project_id, name, status, document,
                       compatible_targets, content_hash, created_by, created_at,
                       published_by, published_at
                FROM annotation.tag_schema_versions
                WHERE project_id = %s AND schema_id = %s
                  AND project_id = NULLIF(current_setting('app.project_id', true), '')
                  AND organization_id = NULLIF(
                      current_setting('app.organization_id', true), ''
                  )
                ORDER BY version
                """,
                (project_id, schema_id),
            )
            return tuple(self._schema_from_row(row) for row in _rows(cursor, cursor.fetchall()))

    def publish_tag_schema_version(
        self, draft: TagSchemaVersion, published: TagSchemaVersion
    ) -> bool:
        with self._db() as (connection, cursor):
            require_repository_scope(cursor, project_id=draft.project_id, region_code=None)
            cursor.execute(
                """
                UPDATE annotation.tag_schema_versions
                SET status = 'PUBLISHED', published_by = %s, published_at = %s
                WHERE schema_id = %s AND version = %s AND status = 'DRAFT'
                  AND content_hash = %s
                  AND project_id = NULLIF(current_setting('app.project_id', true), '')
                  AND organization_id = NULLIF(
                      current_setting('app.organization_id', true), ''
                  )
                RETURNING schema_id
                """,
                (
                    published.published_by,
                    published.published_at,
                    draft.schema_id,
                    draft.version,
                    draft.content_hash,
                ),
            )
            changed = cursor.fetchone() is not None
            if changed:
                for target in published.compatible_targets:
                    cursor.execute(
                        """
                        INSERT INTO annotation.tag_schema_bindings (
                            project_id, region_code, dataset_id,
                            dataset_schema_snapshot_id, task_kind,
                            schema_id, schema_version, created_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT DO NOTHING
                        """,
                        (
                            published.project_id,
                            target.region_code,
                            target.dataset_id,
                            target.dataset_schema_snapshot_id,
                            target.task_kind.value,
                            published.schema_id,
                            published.version,
                            published.published_at,
                        ),
                    )
                    cursor.execute(
                        """
                        SELECT schema_id, schema_version
                        FROM annotation.tag_schema_bindings
                        WHERE project_id = %s AND region_code = %s
                          AND organization_id = NULLIF(
                      current_setting('app.organization_id', true), ''
                  )
                          AND dataset_id = %s AND dataset_schema_snapshot_id = %s
                          AND task_kind = %s
                        """,
                        (
                            published.project_id,
                            target.region_code,
                            target.dataset_id,
                            target.dataset_schema_snapshot_id,
                            target.task_kind.value,
                        ),
                    )
                    owner = cursor.fetchone()
                    owner_identity = None
                    if owner is not None:
                        owner_row = _row(cursor, owner)
                        owner_identity = (
                            str(owner_row["schema_id"]),
                            _as_int(owner_row["schema_version"]),
                        )
                    if owner_identity != (published.schema_id, published.version):
                        raise ValueError(
                            "a Tag Schema target is already bound to another published version"
                        )
            connection.commit()
            return changed

    def resolve_published_schema(
        self,
        *,
        project_id: str,
        region_code: str,
        dataset_id: str,
        dataset_schema_snapshot_id: str,
        task_kind: AnnotationTaskKind,
    ) -> TagSchemaVersion | None:
        with self._db() as (_, cursor):
            from ..task_labels import collection_task_label_binding

            task_binding = collection_task_label_binding(
                cursor,
                project_id=project_id,
                region_code=region_code,
                dataset_id=dataset_id,
                task_kind=task_kind.value,
            )
            if task_binding is not None:
                cursor.execute(
                    """SELECT schema_id,version,project_id,name,status,document,
                       compatible_targets,content_hash,created_by,created_at,
                       published_by,published_at
                    FROM annotation.tag_schema_versions
                    WHERE schema_id=%s AND version=%s AND project_id=%s
                      AND organization_id=NULLIF(current_setting('app.organization_id',true),'')
                      AND status='PUBLISHED'""",
                    (*task_binding, project_id),
                )
                raw = cursor.fetchone()
                return None if raw is None else self._schema_from_row(_row(cursor, raw))
            cursor.execute(
                """
                SELECT schema.schema_id, schema.version, schema.project_id, schema.name,
                       schema.status, schema.document, schema.compatible_targets,
                       schema.content_hash, schema.created_by, schema.created_at,
                       schema.published_by, schema.published_at
                FROM annotation.tag_schema_bindings binding
                JOIN annotation.tag_schema_versions schema
                  ON schema.schema_id = binding.schema_id
                 AND schema.version = binding.schema_version
                 AND schema.project_id = binding.project_id
                 AND schema.organization_id = binding.organization_id
                WHERE binding.project_id = %s AND binding.region_code = %s
                  AND binding.dataset_id = %s
                  AND binding.dataset_schema_snapshot_id = %s
                  AND binding.task_kind = %s AND schema.status = 'PUBLISHED'
                  AND binding.organization_id = NULLIF(
                      current_setting('app.organization_id', true), ''
                  )
                  AND binding.project_id = NULLIF(
                      current_setting('app.project_id', true), ''
                  )
                  AND binding.region_code = NULLIF(
                      current_setting('app.region_code', true), ''
                  )
                """,
                (
                    project_id,
                    region_code,
                    dataset_id,
                    dataset_schema_snapshot_id,
                    task_kind.value,
                ),
            )
            raw = cursor.fetchone()
            return None if raw is None else self._schema_from_row(_row(cursor, raw))

    @staticmethod
    def _schema_from_row(row: Mapping[str, object]) -> TagSchemaVersion:
        return TagSchemaVersion(
            schema_id=str(row["schema_id"]),
            project_id=str(row["project_id"]),
            name=str(row["name"]),
            version=_as_int(row["version"]),
            status=TagSchemaStatus(str(row["status"])),
            document=TagSchemaDocument.model_validate(_as_json(row["document"])),
            compatible_targets=tuple(
                TagSchemaTarget.model_validate(item) for item in _as_json(row["compatible_targets"])
            ),
            content_hash=str(row["content_hash"]),
            created_by=str(row["created_by"]),
            created_at=cast(datetime, row["created_at"]),
            published_by=(None if row["published_by"] is None else str(row["published_by"])),
            published_at=cast(datetime | None, row["published_at"]),
        )
