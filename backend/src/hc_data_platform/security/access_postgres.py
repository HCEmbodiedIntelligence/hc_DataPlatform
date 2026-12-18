"""PostgreSQL access repository composing cohesive domain mixins."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from hc_data_platform.core.dbapi import fence_connection_if_bound, normalize_postgres_dsn

from .access_repository import (
    DEFAULT_MAX_ACTIVE_SESSIONS,
    DEFAULT_SESSION_ABSOLUTE_TTL_SECONDS,
    DEFAULT_SESSION_IDLE_TTL_SECONDS,
    DEFAULT_SESSION_TOUCH_INTERVAL_SECONDS,
    _session_lifecycle_durations,
)
from .internal.access_postgres_accounts import _PostgresAccountsMixin
from .internal.access_postgres_admin import _PostgresAdminAccountsMixin
from .internal.access_postgres_notifications import _PostgresNotificationsMixin
from .internal.access_postgres_org_requests import _PostgresOrgRequestsMixin
from .internal.access_postgres_recovery import _PostgresRecoveryMixin
from .internal.access_postgres_requests import _PostgresRequestsMixin
from .internal.access_postgres_sessions import _PostgresSessionsMixin
from .internal.access_postgres_support import (
    _require_active_organization as _require_active_organization,
)
from .internal.access_postgres_support import (
    _row as _row,
)
from .internal.governance_postgres import PostgresGovernance


class PostgresAccessRepository(
    _PostgresAccountsMixin,
    _PostgresRecoveryMixin,
    _PostgresAdminAccountsMixin,
    _PostgresSessionsMixin,
    _PostgresNotificationsMixin,
    _PostgresOrgRequestsMixin,
    _PostgresRequestsMixin,
    PostgresGovernance,
):
    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        session_idle_ttl_seconds: int = DEFAULT_SESSION_IDLE_TTL_SECONDS,
        session_absolute_ttl_seconds: int = DEFAULT_SESSION_ABSOLUTE_TTL_SECONDS,
        session_touch_interval_seconds: int = DEFAULT_SESSION_TOUCH_INTERVAL_SECONDS,
        max_active_sessions: int = DEFAULT_MAX_ACTIVE_SESSIONS,
    ) -> None:
        _session_lifecycle_durations(
            session_idle_ttl_seconds=session_idle_ttl_seconds,
            session_absolute_ttl_seconds=session_absolute_ttl_seconds,
            session_touch_interval_seconds=session_touch_interval_seconds,
            max_active_sessions=max_active_sessions,
        )
        self._connection_factory: Callable[[], Any] = lambda: fence_connection_if_bound(
            connection_factory()
        )
        self._session_idle_ttl_seconds = session_idle_ttl_seconds
        self._session_absolute_ttl_seconds = session_absolute_ttl_seconds
        self._session_touch_interval_seconds = session_touch_interval_seconds
        self._max_active_sessions = max_active_sessions

    @classmethod
    def from_dsn(
        cls,
        dsn: str,
        *,
        session_idle_ttl_seconds: int = DEFAULT_SESSION_IDLE_TTL_SECONDS,
        session_absolute_ttl_seconds: int = DEFAULT_SESSION_ABSOLUTE_TTL_SECONDS,
        session_touch_interval_seconds: int = DEFAULT_SESSION_TOUCH_INTERVAL_SECONDS,
        max_active_sessions: int = DEFAULT_MAX_ACTIVE_SESSIONS,
    ) -> PostgresAccessRepository:
        normalized = normalize_postgres_dsn(dsn)

        def connect() -> Any:
            from hc_data_platform.core.dbapi import pooled_psycopg_connect

            return pooled_psycopg_connect(normalized)

        return cls(
            connect,
            session_idle_ttl_seconds=session_idle_ttl_seconds,
            session_absolute_ttl_seconds=session_absolute_ttl_seconds,
            session_touch_interval_seconds=session_touch_interval_seconds,
            max_active_sessions=max_active_sessions,
        )
