"""Production psycopg connection factory with fail-closed PostgreSQL RLS scope."""

from __future__ import annotations

import atexit
import os
import time
from collections.abc import Callable
from contextlib import suppress
from queue import Empty, Full, LifoQueue
from threading import Lock
from typing import Any
from uuid import UUID

from hc_data_platform.platform_control.maintenance_contract import MaintenanceContractError

from .context import (
    current_platform_task_lease,
    current_request_context,
    current_writer_permit,
)

_POOL_LOCK = Lock()
_POOLS: dict[tuple[str, Any], _PsycopgConnectionPool] = {}


def normalize_postgres_dsn(dsn: str) -> str:
    return dsn.replace("postgresql+asyncpg://", "postgresql://", 1)


def _row_factory_key(row_factory: Any) -> Any:
    if row_factory is None:
        return None
    try:
        hash(row_factory)
        return row_factory
    except TypeError:
        return id(row_factory)


class _PooledConnection:
    """Pooled psycopg connection wrapper returning clean connections on close/exit."""

    def __init__(self, connection: Any, pool: _PsycopgConnectionPool) -> None:
        self._connection = connection
        self._pool = pool
        self._returned = False

    def _require_active(self) -> Any:
        if self._returned:
            raise RuntimeError("pooled connection has already been returned")
        return self._connection

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def __enter__(self) -> _PooledConnection:
        self._require_active()
        return self

    def commit(self) -> None:
        self._require_active().commit()

    def rollback(self) -> None:
        self._require_active().rollback()

    def cursor(self, *args: Any, **kwargs: Any) -> Any:
        return self._require_active().cursor(*args, **kwargs)

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        return self._require_active().execute(*args, **kwargs)

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._returned:
            return
        try:
            if not self._connection.closed and not self._connection.autocommit:
                if exc_type is None:
                    self._connection.commit()
                else:
                    self._connection.rollback()
        finally:
            self.close()

    def close(self) -> None:
        if self._returned:
            return
        self._returned = True
        self._pool.release(self._connection)


class _PsycopgConnectionPool:
    """Lightweight fork-safe LIFO pool for synchronous psycopg3 connections."""

    def __init__(
        self,
        dsn: str,
        *,
        row_factory: Any = None,
        max_size: int = 16,
        max_idle_seconds: float = 300.0,
    ) -> None:
        self._dsn = dsn
        self._row_factory = row_factory
        self._max_size = max_size
        self._max_idle_seconds = max_idle_seconds
        self._pid = os.getpid()
        self._pid_lock = Lock()
        self._idle: LifoQueue[tuple[float, Any]] = LifoQueue(maxsize=max_size)

    def _reset_on_fork(self) -> None:
        current_pid = os.getpid()
        if current_pid != self._pid:
            with self._pid_lock:
                if current_pid != self._pid:
                    self._idle = LifoQueue(maxsize=self._max_size)
                    self._pid = current_pid

    def _connect_raw(self, psycopg_mod: Any) -> Any:
        if self._row_factory is not None:
            return psycopg_mod.connect(self._dsn, row_factory=self._row_factory)
        return psycopg_mod.connect(self._dsn)

    def acquire(self) -> Any:
        import psycopg

        conn_cls = getattr(psycopg, "Connection", None)
        if not isinstance(conn_cls, type):
            # Test monkeypatched psycopg module: bypass pool completely.
            return self._connect_raw(psycopg)

        self._reset_on_fork()
        now = time.monotonic()
        while True:
            try:
                idle_since, conn = self._idle.get_nowait()
            except Empty:
                break
            if (
                getattr(conn, "closed", True)
                or getattr(conn, "broken", False)
                or (now - idle_since) > self._max_idle_seconds
            ):
                with suppress(Exception):
                    conn.close()
                continue
            return _PooledConnection(conn, self)

        raw = self._connect_raw(psycopg)
        if isinstance(raw, conn_cls):
            # DISCARD ALL on release runs DEALLOCATE ALL on PostgreSQL; disable
            # psycopg3 auto-prepared statements so reused connections never hit
            # InvalidSqlStatementName.
            if hasattr(raw, "prepare_threshold"):
                raw.prepare_threshold = None
            return _PooledConnection(raw, self)
        return raw

    def release(self, conn: Any) -> None:
        import psycopg

        self._reset_on_fork()
        if getattr(conn, "closed", True) or getattr(conn, "broken", False):
            with suppress(Exception):
                conn.close()
            return

        try:
            idle_status = psycopg.pq.TransactionStatus.IDLE
            if conn.info.transaction_status != idle_status:
                conn.rollback()
            conn.autocommit = True
            conn.execute("DISCARD ALL")
            conn.autocommit = False
        except Exception:
            with suppress(Exception):
                conn.close()
            return

        try:
            self._idle.put_nowait((time.monotonic(), conn))
        except Full:
            with suppress(Exception):
                conn.close()

    def close_all(self) -> None:
        while True:
            try:
                _idle_since, conn = self._idle.get_nowait()
            except Empty:
                break
            with suppress(Exception):
                conn.close()


def pooled_psycopg_connect(
    dsn: str,
    *,
    row_factory: Any = None,
    max_size: int = 16,
    max_idle_seconds: float = 300.0,
) -> Any:
    """Acquire a pooled psycopg3 connection for the normalized PostgreSQL DSN."""

    normalized = normalize_postgres_dsn(dsn)
    key = (normalized, _row_factory_key(row_factory))
    pool = _POOLS.get(key)
    if pool is None:
        with _POOL_LOCK:
            pool = _POOLS.get(key)
            if pool is None:
                pool = _PsycopgConnectionPool(
                    normalized,
                    row_factory=row_factory,
                    max_size=max_size,
                    max_idle_seconds=max_idle_seconds,
                )
                _POOLS[key] = pool
    return pool.acquire()


def close_all_connection_pools() -> None:
    """Close all idle pooled psycopg3 connections at process shutdown."""

    with _POOL_LOCK:
        pools = list(_POOLS.values())
        _POOLS.clear()
    for pool in pools:
        pool.close_all()


atexit.register(close_all_connection_pools)


def psycopg_connection_factory(dsn: str) -> Callable[[], Any]:
    normalized = normalize_postgres_dsn(dsn)

    def connect() -> Any:
        context = current_request_context()
        if context.project_id is None and context.organization_id is None:
            raise RuntimeError(
                "a verified organization or project scope is required before opening PostgreSQL"
            )
        raw_connection = pooled_psycopg_connect(normalized)
        try:
            # Bind tenant RLS session GUCs and verify directory retirement in a single
            # round-trip while serializing with directory retirement on organization_id.
            checkout_cursor = raw_connection.execute(
                """
                WITH cfg AS (
                    SELECT
                        set_config('app.organization_id', %s, false) AS org,
                        set_config('app.project_id', %s, false) AS proj,
                        set_config('app.region_code', %s, false),
                        set_config('app.subject_id', %s, false),
                        set_config('app.request_id', %s, false),
                        set_config('app.service_identity', %s, false),
                        set_config('app.platform_admin', %s, false),
                        set_config('app.is_admin', %s, false)
                )
                SELECT CASE
                    WHEN cfg.org <> '' THEN (
                        SELECT access_control.directory_retired(cfg.org, cfg.proj)
                        FROM (
                            SELECT pg_advisory_xact_lock_shared(
                                hashtextextended('directory/' || cfg.org, 0)
                            )
                            OFFSET 0
                        ) AS _lock
                    )
                    ELSE false
                END
                FROM cfg
                """,
                (
                    context.organization_id or "",
                    context.project_id or "",
                    context.region_code or "",
                    context.subject_id or "",
                    context.request_id,
                    "true" if context.service_identity else "false",
                    "true" if context.platform_admin else "false",
                    "true" if context.platform_admin else "false",
                ),
            )
            retired = checkout_cursor.fetchone() if checkout_cursor is not None else None
            if retired and retired[0]:
                from hc_data_platform.security.directory_changes import unknown_scope

                raise unknown_scope()
        except BaseException:
            raw_connection.close()
            raise
        return fence_connection_if_bound(raw_connection)

    return connect


def fence_connection_if_bound(connection: Any) -> Any:
    """Validate every ambient database fence in the transaction that commits the write."""

    permit_id = current_writer_permit()
    task_lease_id = current_platform_task_lease()
    if permit_id is None and task_lease_id is None:
        return connection
    return _FencedConnection(connection, permit_id=permit_id, task_lease_id=task_lease_id)


class _FencedConnection:
    """Validate the request permit in the same transaction immediately before commit."""

    def __init__(
        self,
        connection: Any,
        *,
        permit_id: UUID | None,
        task_lease_id: UUID | None,
    ) -> None:
        self._connection = connection
        self._permit_id = permit_id
        self._task_lease_id = task_lease_id

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def __enter__(self) -> _FencedConnection:
        self._connection.__enter__()
        return self

    def __exit__(self, *args: object) -> object:
        exception_type = args[0] if args else None
        if exception_type is None:
            try:
                self._assert_permit()
            except BaseException as exc:
                self._connection.__exit__(type(exc), exc, exc.__traceback__)
                raise
        return self._connection.__exit__(*args)

    def commit(self) -> None:
        self._assert_permit()
        self._connection.commit()

    def _assert_permit(self) -> None:
        try:
            if self._task_lease_id is not None:
                self._connection.execute(
                    "SELECT platform.assert_task_lease(%s)",
                    (self._task_lease_id,),
                )
            if self._permit_id is not None:
                self._connection.execute(
                    "SELECT platform.assert_writer_permit(%s)",
                    (self._permit_id,),
                )
        except Exception as exc:
            code = str(exc).partition("\n")[0].strip()
            if code.startswith("PLATFORM_") and code.replace("_", "").isalnum():
                raise MaintenanceContractError(
                    code, "database write fence validation failed"
                ) from exc
            raise
