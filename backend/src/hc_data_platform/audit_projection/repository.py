"""RLS-scoped storage access for the P19 audit projection."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol


@dataclass(frozen=True, slots=True)
class AuditQueryFilters:
    occurred_from: datetime
    occurred_to: datetime
    actor_ids: tuple[str, ...] = ()
    event_names: tuple[str, ...] = ()
    resource_types: tuple[str, ...] = ()
    resource_id: str | None = None
    outcomes: tuple[str, ...] = ()
    risk_levels: tuple[str, ...] = ()
    request_id: str | None = None


@dataclass(frozen=True, slots=True)
class AuditEventRecord:
    audit_id: str
    organization_id: str
    project_id: str
    region_code: str | None
    actor_id: str
    action: str
    resource_type: str
    resource_id: str
    request_id: str
    before_hash: str | None
    after_hash: str | None
    occurred_at: datetime
    detail_hints: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class AuditMetrics:
    today: int
    high_risk: int
    failed: int
    active_actors: int


@dataclass(frozen=True, slots=True)
class AuditFacetValues:
    event_names: tuple[str, ...]
    actor_ids: tuple[str, ...]
    resource_types: tuple[str, ...]
    outcomes: tuple[str, ...]
    risk_levels: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AuditIntegritySummary:
    status: Literal["PASSED", "FAILED"]
    checked_event_count: int
    checked_chain_count: int
    verified_through: datetime | None


class AuditProjectionRepository(Protocol):
    def integrity(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
    ) -> AuditIntegritySummary: ...

    def metrics(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        filters: AuditQueryFilters,
        snapshot_at: datetime,
    ) -> AuditMetrics: ...

    def facets(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        filters: AuditQueryFilters,
        snapshot_at: datetime,
    ) -> AuditFacetValues: ...

    def list_events(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        filters: AuditQueryFilters,
        snapshot_at: datetime,
        anchor: tuple[datetime, str] | None,
        direction: str,
        limit: int,
    ) -> tuple[AuditEventRecord, ...]: ...

    def get_event(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        event_id: str,
    ) -> AuditEventRecord | None: ...

    def resolve_actor_display_names(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        actor_ids: Sequence[str],
    ) -> dict[str, str]: ...

    def resolve_resource_display_names(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        resources: Sequence[tuple[str, str]],
    ) -> dict[tuple[str, str], str]: ...


class DbApiCursor(Protocol):
    description: Sequence[Sequence[object] | object] | None

    def execute(self, query: str, params: Sequence[object] | None = None) -> object: ...

    def fetchone(self) -> object | None: ...

    def fetchall(self) -> list[object]: ...

    def close(self) -> None: ...


class DbApiConnection(Protocol):
    def cursor(self) -> DbApiCursor: ...

    def close(self) -> None: ...


ConnectionFactory = Callable[[], DbApiConnection]


from .internal.repository_memory import (
    InMemoryAuditProjectionRepository as InMemoryAuditProjectionRepository,
)
from .internal.repository_postgres import (
    PostgresAuditProjectionRepository as PostgresAuditProjectionRepository,
)
from .internal.sql_helpers import _extract_detail_hints as _extract_detail_hints
