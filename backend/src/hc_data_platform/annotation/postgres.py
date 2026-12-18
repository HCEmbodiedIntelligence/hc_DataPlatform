"""Synchronous PostgreSQL adapter for the annotation repository port."""

from __future__ import annotations

from .internal.postgres_contracts import (
    _TASK_COLUMNS as _TASK_COLUMNS,
)
from .internal.postgres_contracts import (
    ConnectionFactory as ConnectionFactory,
)
from .internal.postgres_contracts import (
    DbApiConnection as DbApiConnection,
)
from .internal.postgres_contracts import (
    DbApiCursor as DbApiCursor,
)
from .internal.postgres_contracts import (
    _as_int as _as_int,
)
from .internal.postgres_contracts import (
    _as_json as _as_json,
)
from .internal.postgres_contracts import (
    _data_ref as _data_ref,
)
from .internal.postgres_contracts import (
    _row as _row,
)
from .internal.postgres_contracts import (
    _rows as _rows,
)
from .internal.postgres_contracts import (
    data_ref_json as data_ref_json,
)
from .internal.postgres_contracts import (
    require_repository_scope as require_repository_scope,
)
from .internal.postgres_schemas import _PostgresAnnotationSchemasMixin
from .internal.postgres_tasks import _PostgresAnnotationTasksMixin


class PostgresAnnotationRepository(_PostgresAnnotationTasksMixin, _PostgresAnnotationSchemasMixin):
    """PostgreSQL implementation with row locking and state-version CAS."""

    def __init__(self, connection_factory: ConnectionFactory) -> None:
        self._connection_factory = connection_factory
