"""In-memory scoped reference implementation for P19 audit projection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from threading import RLock
from typing import Literal

from .repository_contracts import (
    AuditEventRecord,
    AuditFacetValues,
    AuditIntegritySummary,
    AuditMetrics,
    AuditQueryFilters,
)
from .sql_helpers import _matches, _outcome, _risk


class InMemoryAuditProjectionRepository:
    """Thread-safe reference store used by P19 unit and router-contract tests."""

    def __init__(
        self,
        events: tuple[AuditEventRecord, ...] = (),
        *,
        integrity_status: Literal["PASSED", "FAILED"] = "PASSED",
        actor_names: Mapping[str, str] | None = None,
        resource_names: Mapping[tuple[str, str], str] | None = None,
    ) -> None:
        if integrity_status not in {"PASSED", "FAILED"}:
            raise ValueError("integrity_status must be PASSED or FAILED")
        self._events = list(events)
        self._lock = RLock()
        self._integrity_status = integrity_status
        self._actor_names = {str(k): str(v) for k, v in (actor_names or {}).items()}
        self._resource_names = {
            (str(rtype).strip().lower(), str(rid)): str(v)
            for (rtype, rid), v in (resource_names or {}).items()
        }

    def add(self, event: AuditEventRecord) -> None:
        with self._lock:
            self._events.append(event)

    def integrity(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
    ) -> AuditIntegritySummary:
        with self._lock:
            visible = tuple(
                event
                for event in self._events
                if event.organization_id == organization_id
                and event.project_id == project_id
                and event.region_code == region_code
            )
        return AuditIntegritySummary(
            status=self._integrity_status,
            checked_event_count=len(visible),
            checked_chain_count=1 if visible else 0,
            verified_through=max((event.occurred_at for event in visible), default=None),
        )

    def metrics(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        filters: AuditQueryFilters,
        snapshot_at: datetime,
    ) -> AuditMetrics:
        records = self._filtered(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            filters=filters,
            snapshot_at=snapshot_at,
        )
        return AuditMetrics(
            today=sum(record.occurred_at.date() == snapshot_at.date() for record in records),
            high_risk=sum(_risk(record.action)[0] in {"HIGH", "CRITICAL"} for record in records),
            failed=sum(_outcome(record.action) in {"DENIED", "FAILED"} for record in records),
            active_actors=len({record.actor_id for record in records}),
        )

    def facets(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        filters: AuditQueryFilters,
        snapshot_at: datetime,
    ) -> AuditFacetValues:
        records = self._filtered(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            filters=filters,
            snapshot_at=snapshot_at,
        )
        return AuditFacetValues(
            event_names=tuple(sorted({record.action for record in records}))[:500],
            actor_ids=tuple(sorted({record.actor_id for record in records}))[:500],
            resource_types=tuple(sorted({record.resource_type.upper() for record in records}))[
                :500
            ],
            outcomes=tuple(sorted({_outcome(record.action) for record in records})),
            risk_levels=tuple(sorted({_risk(record.action)[0] for record in records})),
        )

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
    ) -> tuple[AuditEventRecord, ...]:
        records = self._filtered(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            filters=filters,
            snapshot_at=snapshot_at,
        )
        records.sort(key=lambda event: (event.occurred_at, event.audit_id), reverse=True)
        if anchor is not None:
            if direction == "after":
                records = [
                    event for event in records if (event.occurred_at, event.audit_id) < anchor
                ]
            else:
                records = [
                    event for event in records if (event.occurred_at, event.audit_id) > anchor
                ]
                records.reverse()
        return tuple(records[:limit])

    def get_event(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        event_id: str,
    ) -> AuditEventRecord | None:
        with self._lock:
            return next(
                (
                    event
                    for event in self._events
                    if event.audit_id == event_id
                    and event.organization_id == organization_id
                    and event.project_id == project_id
                    and event.region_code == region_code
                ),
                None,
            )

    def resolve_actor_display_names(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        actor_ids: Sequence[str],
    ) -> dict[str, str]:
        del organization_id, project_id, region_code
        with self._lock:
            return {
                actor_id: self._actor_names[actor_id]
                for actor_id in actor_ids
                if actor_id in self._actor_names
            }

    def resolve_resource_display_names(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        resources: Sequence[tuple[str, str]],
    ) -> dict[tuple[str, str], str]:
        del organization_id, project_id, region_code
        with self._lock:
            resolved: dict[tuple[str, str], str] = {}
            for rtype, rid in resources:
                key = (rtype.strip().lower(), rid)
                if key in self._resource_names:
                    resolved[key] = self._resource_names[key]
            return resolved

    def _filtered(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        filters: AuditQueryFilters,
        snapshot_at: datetime,
    ) -> list[AuditEventRecord]:
        with self._lock:
            return [
                event
                for event in self._events
                if _matches(
                    event,
                    organization_id=organization_id,
                    project_id=project_id,
                    region_code=region_code,
                    filters=filters,
                    snapshot_at=snapshot_at,
                )
            ]
