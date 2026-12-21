"""Session-level PostgreSQL advisory lock for dataset mutations."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any, Protocol


class DbApiCursor(Protocol):
    def execute(self, operation: str, parameters: Sequence[object] = ()) -> object: ...

    def fetchone(self) -> Sequence[Any] | None: ...

    def fetchall(self) -> Sequence[Sequence[Any]]: ...

    def close(self) -> None: ...


class DbApiConnection(Protocol):
    def cursor(self) -> DbApiCursor: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def close(self) -> None: ...


DbApiConnectionFactory = Callable[[], DbApiConnection]


def _dump_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class PostgresAdvisoryDatasetLock:
    """Session-level PostgreSQL advisory lock spanning DB and storage commits."""

    def __init__(self, connection_factory: DbApiConnectionFactory) -> None:
        self._connection_factory = connection_factory

    @contextmanager
    def acquire(self, project_id: str, dataset_id: str) -> Iterator[None]:
        connection = self._connection_factory()
        cursor = connection.cursor()
        # PostgreSQL text parameters reject NUL separators. Canonical JSON keeps
        # the three lock components unambiguous and stable for hashtextextended().
        lock_name = _dump_json(("hc-lance-catalog", project_id, dataset_id))
        acquired = False
        try:
            cursor.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (lock_name,))
            acquired = True
            yield
        finally:
            try:
                if acquired:
                    cursor.execute(
                        "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
                        (lock_name,),
                    )
            finally:
                cursor.close()
                connection.close()
