"""Synchronous PostgreSQL adapter for the annotation repository port.

The adapter accepts a DB-API 2 connection factory (for example a psycopg pool's
``connection`` wrapper). The driver remains an application-composition choice, so
importing this module does not add a mandatory database dependency to unit tests.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol, cast

from hc_data_platform.episode_store.models import DataVersionRef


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


_TASK_COLUMNS = """
task_id, project_id, region_code, dataset_id, dataset_version, rollout_id, assignee_id,
base_lance_version, base_step_count, tag_schema_id, tag_schema_version,
task_kind, creation_source, source_workflow_id,
current_revision, state_version, status, submitted_revision, submitted_by,
current_submission_id,
approved_revision, approved_review_id, etag, created_at, updated_at, data_ref
""".strip()


def _row(cursor: DbApiCursor, raw: object) -> dict[str, object]:
    if isinstance(raw, Mapping):
        return {str(key): value for key, value in raw.items()}
    if cursor.description is None:
        raise RuntimeError("database cursor did not describe its result columns")
    values = cast(Sequence[object], raw)
    names = [str(column[0]) for column in cursor.description]
    return dict(zip(names, values, strict=True))


def _rows(cursor: DbApiCursor, values: Sequence[object]) -> tuple[dict[str, object], ...]:
    return tuple(_row(cursor, value) for value in values)


def _as_int(value: object) -> int:
    return int(cast(Any, value))


def _as_json(value: object) -> Any:
    if isinstance(value, str):
        return json.loads(value)
    return value


def data_ref_json(ref: DataVersionRef | None) -> str | None:
    return None if ref is None else ref.model_dump_json()


def _data_ref(row: Mapping[str, object]) -> DataVersionRef | None:
    value = row.get("data_ref")
    return None if value is None else DataVersionRef.model_validate(_as_json(value))


def require_repository_scope(
    cursor: DbApiCursor,
    *,
    project_id: str,
    region_code: str | None,
    organization_id: str | None = None,
) -> None:
    """Reject writes when the selected DB scope is not the target scope.

    RLS remains the database backstop, but an owner/superuser connection can bypass
    RLS.  Repository writes therefore verify the selected scope explicitly too.
    Project-wide Schema rows intentionally omit ``region_code``; task rows do not.
    """

    cursor.execute(
        """
        SELECT NULLIF(current_setting('app.project_id', true), '') = %s::text
           AND (
               %s::text IS NULL
               OR NULLIF(current_setting('app.region_code', true), '') = %s::text
           ) AND (
               %s::text IS NULL
               OR NULLIF(current_setting('app.organization_id', true), '') = %s::text
           )
        """,
        (project_id, region_code, region_code, organization_id, organization_id),
    )
    raw = cursor.fetchone()
    if isinstance(raw, Mapping):
        allowed = bool(next(iter(raw.values()), False))
    else:
        allowed = raw is not None and bool(tuple(cast(Sequence[object], raw))[0])
    if not allowed:
        raise PermissionError("annotation repository scope mismatch")


from .internal.postgres_schemas import _PostgresAnnotationSchemasMixin
from .internal.postgres_tasks import _PostgresAnnotationTasksMixin


class PostgresAnnotationRepository(_PostgresAnnotationTasksMixin, _PostgresAnnotationSchemasMixin):
    """PostgreSQL implementation with row locking and state-version CAS."""

    def __init__(self, connection_factory: ConnectionFactory) -> None:
        self._connection_factory = connection_factory
