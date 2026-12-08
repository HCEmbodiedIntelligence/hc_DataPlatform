"""RLS-scoped storage access for the P19 audit projection."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from threading import RLock
from typing import Literal, Protocol, cast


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


_SAFE_DETAIL_KEYS = frozenset(
    {
        "endpoint",
        "dataset_id",
        "dataset_name",
        "version_id",
        "display_version",
        "collection_task_id",
        "task_name",
        "task_code",
        "task_id",
        "recording_id",
        "episode_id",
        "robot_id",
        "display_name",
        "name",
        "file_name",
        "filename",
        "source_path",
        "batch_number",
        "issue_type",
        "revision",
        "archive_format",
    }
)
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]+")
_WHITESPACE = re.compile(r"\s+")
_TIMEZONE_SET_LOCAL_SQL: dict[str, str] = {
    "UTC": "SET LOCAL TIME ZONE 'UTC'",
    "Asia/Shanghai": "SET LOCAL TIME ZONE 'Asia/Shanghai'",
}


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


def _row(cursor: DbApiCursor, raw: object) -> dict[str, object]:
    if isinstance(raw, Mapping):
        return {str(key): value for key, value in raw.items()}
    if cursor.description is None:
        raise RuntimeError("database cursor did not describe result columns")
    names = tuple(
        str(column[0]) if isinstance(column, Sequence) else str(column)
        for column in cursor.description
    )
    return dict(zip(names, cast(Sequence[object], raw), strict=True))


def _integer(value: object, *, field: str) -> int:
    """Coerce a DB aggregate while rejecting non-numeric adapter values."""

    try:
        return int(str(value))
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"audit aggregate {field} is not an integer") from exc


def _sanitize_hint(value: object) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, (str, int, float)):
        return None
    cleaned = _WHITESPACE.sub(" ", _CONTROL_CHARS.sub(" ", str(value))).strip()
    if not cleaned:
        return None
    return cleaned[:128]


def _extract_detail_hints(raw_details: object) -> tuple[tuple[str, str], ...]:
    details: object = raw_details
    if isinstance(details, str):
        try:
            details = json.loads(details)
        except ValueError:
            return ()
    if not isinstance(details, Mapping):
        return ()
    hints: list[tuple[str, str]] = []
    for key in sorted(_SAFE_DETAIL_KEYS):
        if key not in details:
            continue
        cleaned = _sanitize_hint(details[key])
        if cleaned is not None:
            hints.append((key, cleaned))
    return tuple(hints)


def _short_id(value: str) -> str:
    if len(value) <= 16:
        return value
    if (
        len(value) == 36
        and value[8] == "-"
        and value[13] == "-"
        and value[18] == "-"
        and value[23] == "-"
    ):
        return value[:8]
    return value[:12]


def _safe_fetchall(
    connection: DbApiConnection,
    cursor: DbApiCursor,
    query: str,
    params: Sequence[object],
) -> list[dict[str, object]]:
    use_savepoint = not bool(getattr(connection, "autocommit", False))
    if use_savepoint:
        cursor.execute("SAVEPOINT audit_label_lookup")
    try:
        cursor.execute(query, params)
        rows = [_row(cursor, raw) for raw in cursor.fetchall()]
    except Exception:
        if use_savepoint:
            with suppress(Exception):
                cursor.execute("ROLLBACK TO SAVEPOINT audit_label_lookup")
                cursor.execute("RELEASE SAVEPOINT audit_label_lookup")
        return []
    if use_savepoint:
        with suppress(Exception):
            cursor.execute("RELEASE SAVEPOINT audit_label_lookup")
    return rows


def _close_cleanly(connection: DbApiConnection, cursor: DbApiCursor) -> None:
    with suppress(Exception):
        rollback = getattr(connection, "rollback", None)
        if callable(rollback):
            rollback()
    cursor.close()
    connection.close()


def _record(row: Mapping[str, object]) -> AuditEventRecord:
    occurred_at = row.get("occurred_at")
    if not isinstance(occurred_at, datetime) or occurred_at.tzinfo is None:
        raise RuntimeError("audit event occurred_at must be timezone-aware")
    return AuditEventRecord(
        audit_id=str(row["audit_id"]),
        organization_id=str(row["organization_id"]),
        project_id=str(row["project_id"]),
        region_code=None if row.get("region_code") is None else str(row["region_code"]),
        actor_id=str(row["actor_id"]),
        action=str(row["action"]),
        resource_type=str(row["resource_type"]),
        resource_id=str(row["resource_id"]),
        request_id=str(row["request_id"]),
        before_hash=None if row.get("before_hash") is None else str(row["before_hash"]),
        after_hash=None if row.get("after_hash") is None else str(row["after_hash"]),
        occurred_at=occurred_at,
        detail_hints=_extract_detail_hints(row.get("details")),
    )


class PostgresAuditProjectionRepository:
    """Production P19 reader over ``core.audit_events``.

    The connection factory has already selected the request organization,
    project, and region in PostgreSQL. Explicit predicates below are defense
    in depth and make the intended scope obvious in every query plan.
    """

    def __init__(self, connection_factory: ConnectionFactory) -> None:
        self._connection_factory = connection_factory

    def integrity(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
    ) -> AuditIntegritySummary:
        """Verify exactly the reader's selected organization/project/region chain.

        The query recomputes every event digest from the immutable source
        columns and verifies sequence, predecessor, and head facts.  Because
        ``core.audit_integrity_event_hash`` serializes ``timestamptz`` via
        ``jsonb_build_object(...)::text`` using the session timezone, events
        whose structure is intact are re-checked against ``UTC`` and
        ``Asia/Shanghai`` when initial verification hits a timezone mismatch.
        It never selects ``details`` into Python or returns a hash to the
        caller.
        """

        normalized_region = region_code or ""
        connection = self._connection_factory()
        cursor = connection.cursor()
        initial_timezone: str | None = None
        switched_timezone = False
        try:
            cursor.execute(
                """
                WITH visible AS (
                    SELECT audit.audit_id,
                           audit.organization_id,
                           audit.project_id,
                           audit.region_code,
                           audit.actor_id,
                           audit.action,
                           audit.resource_type,
                           audit.resource_id,
                           audit.request_id,
                           audit.before_hash,
                           audit.after_hash,
                           audit.details,
                           audit.occurred_at,
                           entry.sequence_no,
                           entry.previous_event_hash,
                           entry.event_hash,
                           row_number() OVER (
                               ORDER BY entry.sequence_no NULLS LAST
                           ) AS expected_sequence_no,
                           lag(entry.event_hash) OVER (
                               ORDER BY entry.sequence_no NULLS LAST
                           ) AS expected_previous_event_hash
                      FROM core.audit_events AS audit
                      LEFT JOIN core.audit_integrity_entries AS entry
                        ON entry.audit_id = audit.audit_id
                       AND entry.organization_id = audit.organization_id
                     WHERE audit.organization_id = %s
                       AND audit.project_id = %s
                       AND ((%s::text = '' AND audit.region_code IS NULL)
                            OR audit.region_code = NULLIF(%s::text, ''))
                ),
                checked AS (
                    SELECT audit_id::text AS audit_id_text,
                           occurred_at,
                           expected_sequence_no,
                           event_hash,
                           (
                               sequence_no IS NOT NULL
                               AND event_hash IS NOT NULL
                               AND sequence_no = expected_sequence_no
                               AND previous_event_hash IS NOT DISTINCT FROM
                                   expected_previous_event_hash
                           ) AS structure_valid,
                           COALESCE(
                               event_hash = core.audit_integrity_event_hash(
                                   previous_event_hash,
                                   audit_id,
                                   organization_id,
                                   project_id,
                                   region_code,
                                   actor_id,
                                   action,
                                   resource_type,
                                   resource_id,
                                   request_id,
                                   before_hash,
                                   after_hash,
                                   details,
                                   occurred_at
                               ),
                               false
                           ) AS hash_valid
                      FROM visible
                ),
                event_check AS (
                    SELECT count(*)::bigint AS checked_event_count,
                           max(occurred_at) AS verified_through,
                           COALESCE(bool_and(structure_valid), true) AS structure_valid,
                           COALESCE(
                               array_agg(audit_id_text) FILTER (
                                   WHERE structure_valid AND NOT hash_valid
                               ),
                               ARRAY[]::text[]
                           ) AS mismatch_ids
                      FROM checked
                ),
                tail AS (
                    SELECT event_hash
                      FROM checked
                     ORDER BY expected_sequence_no DESC
                     LIMIT 1
                ),
                head AS (
                    SELECT last_sequence, last_event_hash
                      FROM core.audit_integrity_heads
                     WHERE organization_id = %s
                       AND project_id = %s
                       AND region_code = %s
                )
                SELECT event_check.checked_event_count,
                       CASE WHEN event_check.checked_event_count > 0 THEN 1 ELSE 0 END
                           AS checked_chain_count,
                       event_check.verified_through,
                       CASE
                           WHEN event_check.checked_event_count = 0
                               THEN event_check.structure_valid
                                    AND NOT EXISTS (SELECT 1 FROM head)
                           ELSE event_check.structure_valid
                                AND EXISTS (
                                    SELECT 1
                                      FROM head, tail
                                     WHERE head.last_sequence = event_check.checked_event_count
                                       AND head.last_event_hash = tail.event_hash
                                )
                       END AS structure_verified,
                       event_check.mismatch_ids,
                       current_setting('TIMEZONE') AS session_timezone
                  FROM event_check
                """,
                (
                    organization_id,
                    project_id,
                    normalized_region,
                    normalized_region,
                    organization_id,
                    project_id,
                    normalized_region,
                ),
            )
            raw = cursor.fetchone()
            if raw is None:
                raise RuntimeError("audit integrity verification returned no result")
            values = _row(cursor, raw)
            structure_verified = values.get("structure_verified")
            if not isinstance(structure_verified, bool):
                raise RuntimeError("audit integrity structure verification is not boolean")
            verified_through = values.get("verified_through")
            if verified_through is not None and (
                not isinstance(verified_through, datetime) or verified_through.tzinfo is None
            ):
                raise RuntimeError("audit integrity verified_through must be timezone-aware")
            raw_mismatches = values.get("mismatch_ids")
            remaining_ids = [
                str(item)
                for item in (raw_mismatches if isinstance(raw_mismatches, Sequence) else ())
                if item is not None
            ]
            session_tz = values.get("session_timezone")
            initial_timezone = str(session_tz) if isinstance(session_tz, str) else None
            if structure_verified and remaining_ids:
                fallback_timezones: list[str] = []
                upper_tz = (initial_timezone or "").upper()
                if upper_tz not in {"UTC", "ETC/UTC", "GMT"}:
                    fallback_timezones.append("UTC")
                if initial_timezone != "Asia/Shanghai":
                    fallback_timezones.append("Asia/Shanghai")
                for tz_name in fallback_timezones:
                    if not remaining_ids:
                        break
                    cursor.execute(_TIMEZONE_SET_LOCAL_SQL[tz_name])
                    switched_timezone = True
                    cursor.execute(
                        """
                        SELECT audit.audit_id::text AS audit_id
                          FROM core.audit_events AS audit
                          JOIN core.audit_integrity_entries AS entry
                            ON entry.audit_id = audit.audit_id
                           AND entry.organization_id = audit.organization_id
                         WHERE audit.organization_id = %s
                           AND audit.project_id = %s
                           AND ((%s::text = '' AND audit.region_code IS NULL)
                                OR audit.region_code = NULLIF(%s::text, ''))
                           AND audit.audit_id = ANY(%s::uuid[])
                           AND entry.event_hash IS DISTINCT FROM core.audit_integrity_event_hash(
                               entry.previous_event_hash,
                               audit.audit_id,
                               audit.organization_id,
                               audit.project_id,
                               audit.region_code,
                               audit.actor_id,
                               audit.action,
                               audit.resource_type,
                               audit.resource_id,
                               audit.request_id,
                               audit.before_hash,
                               audit.after_hash,
                               audit.details,
                               audit.occurred_at
                           )
                        """,
                        (
                            organization_id,
                            project_id,
                            normalized_region,
                            normalized_region,
                            list(remaining_ids),
                        ),
                    )
                    remaining_ids = [
                        str(_row(cursor, row)["audit_id"]) for row in cursor.fetchall()
                    ]

            verified = structure_verified and not remaining_ids
            return AuditIntegritySummary(
                status="PASSED" if verified else "FAILED",
                checked_event_count=_integer(
                    values["checked_event_count"], field="checked_event_count"
                ),
                checked_chain_count=_integer(
                    values["checked_chain_count"], field="checked_chain_count"
                ),
                verified_through=verified_through,
            )
        finally:
            if switched_timezone and initial_timezone:
                with suppress(Exception):
                    cursor.execute("SELECT set_config('TimeZone', %s, true)", (initial_timezone,))
            _close_cleanly(connection, cursor)

    def metrics(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        filters: AuditQueryFilters,
        snapshot_at: datetime,
    ) -> AuditMetrics:
        where, params = _where(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            filters=filters,
            snapshot_at=snapshot_at,
            anchor=None,
            direction="after",
        )
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            cursor.execute(
                f"""
                SELECT
                    count(*) FILTER (
                        WHERE audit.occurred_at >= date_trunc('day', %s::timestamptz)
                    ) AS today,
                    count(*) FILTER (WHERE {_risk_sql()!s} IN ('HIGH', 'CRITICAL')) AS high_risk,
                    count(*) FILTER (WHERE {_outcome_sql()!s} IN ('DENIED', 'FAILED')) AS failed,
                    count(DISTINCT audit.actor_id) AS active_actors
                  FROM core.audit_events AS audit
                 WHERE {where}
                """,
                (snapshot_at, *params),
            )
            raw = cursor.fetchone()
            if raw is None:
                return AuditMetrics(today=0, high_risk=0, failed=0, active_actors=0)
            values = _row(cursor, raw)
            return AuditMetrics(
                today=_integer(values["today"], field="today"),
                high_risk=_integer(values["high_risk"], field="high_risk"),
                failed=_integer(values["failed"], field="failed"),
                active_actors=_integer(values["active_actors"], field="active_actors"),
            )
        finally:
            cursor.close()
            connection.close()

    def facets(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        filters: AuditQueryFilters,
        snapshot_at: datetime,
    ) -> AuditFacetValues:
        where, params = _where(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            filters=filters,
            snapshot_at=snapshot_at,
            anchor=None,
            direction="after",
        )
        selections = (
            "audit.action",
            "audit.actor_id",
            "upper(audit.resource_type)",
            _outcome_sql(),
            _risk_sql(),
        )
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            values: list[tuple[str, ...]] = []
            for selection in selections:
                cursor.execute(
                    f"""
                    SELECT DISTINCT {selection} AS value
                      FROM core.audit_events AS audit
                     WHERE {where}
                     ORDER BY value ASC
                     LIMIT 500
                    """,
                    params,
                )
                values.append(tuple(str(_row(cursor, raw)["value"]) for raw in cursor.fetchall()))
            return AuditFacetValues(
                event_names=values[0],
                actor_ids=values[1],
                resource_types=values[2],
                outcomes=values[3],
                risk_levels=values[4],
            )
        finally:
            cursor.close()
            connection.close()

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
        where, params = _where(
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
            filters=filters,
            snapshot_at=snapshot_at,
            anchor=anchor,
            direction=direction,
        )
        order = (
            "audit.occurred_at ASC, audit.audit_id::text ASC"
            if direction == "before"
            else "audit.occurred_at DESC, audit.audit_id::text DESC"
        )
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            cursor.execute(
                f"""
                SELECT audit.audit_id::text AS audit_id,
                       audit.organization_id,
                       audit.project_id,
                       audit.region_code,
                       audit.actor_id,
                       audit.action,
                       audit.resource_type,
                       audit.resource_id,
                       audit.request_id,
                       audit.before_hash,
                       audit.after_hash,
                       audit.details,
                       audit.occurred_at
                  FROM core.audit_events AS audit
                 WHERE {where}
                 ORDER BY {order}
                 LIMIT %s
                """,
                (*params, limit),
            )
            rows = tuple(_record(_row(cursor, raw)) for raw in cursor.fetchall())
            return tuple(reversed(rows)) if direction == "before" else rows
        finally:
            cursor.close()
            connection.close()

    def get_event(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        event_id: str,
    ) -> AuditEventRecord | None:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            cursor.execute(
                """
                SELECT audit.audit_id::text AS audit_id,
                       audit.organization_id,
                       audit.project_id,
                       audit.region_code,
                       audit.actor_id,
                       audit.action,
                       audit.resource_type,
                       audit.resource_id,
                       audit.request_id,
                       audit.before_hash,
                       audit.after_hash,
                       audit.details,
                       audit.occurred_at
                  FROM core.audit_events AS audit
                 WHERE audit.organization_id = %s
                   AND audit.project_id = %s
                   AND audit.audit_id::text = %s
                   AND ((%s::text IS NULL AND audit.region_code IS NULL)
                        OR audit.region_code = %s)
                """,
                (organization_id, project_id, event_id, region_code, region_code),
            )
            raw = cursor.fetchone()
            return None if raw is None else _record(_row(cursor, raw))
        finally:
            cursor.close()
            connection.close()

    def resolve_actor_display_names(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        actor_ids: Sequence[str],
    ) -> dict[str, str]:
        del project_id, region_code
        candidates = tuple(
            dict.fromkeys(
                actor_id
                for actor_id in actor_ids
                if actor_id and not actor_id.startswith("system")
            )
        )
        if not candidates:
            return {}
        resolved: dict[str, str] = {}
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            account_rows = _safe_fetchall(
                connection,
                cursor,
                """
                SELECT principal_id::text AS principal_id,
                       display_name,
                       display_username,
                       canonical_username
                  FROM access_control.accounts
                 WHERE principal_id::text = ANY(%s)
                """,
                (list(candidates),),
            )
            for row in account_rows:
                principal_id = str(row["principal_id"])
                display_name = _sanitize_hint(row.get("display_name"))
                username = _sanitize_hint(row.get("display_username")) or _sanitize_hint(
                    row.get("canonical_username")
                )
                if display_name and username and display_name != username:
                    label = f"{display_name} ({username})"
                else:
                    label = display_name or username
                if label:
                    resolved[principal_id] = label[:256]

            unresolved = [actor_id for actor_id in candidates if actor_id not in resolved]
            if unresolved:
                robot_rows = _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT robot_id, display_name
                      FROM robotics.robot_assets
                     WHERE organization_id = %s
                       AND robot_id = ANY(%s)
                    """,
                    (organization_id, unresolved),
                )
                for row in robot_rows:
                    robot_id = str(row["robot_id"])
                    robot_name = _sanitize_hint(row.get("display_name")) or _short_id(robot_id)
                    resolved[robot_id] = f"机器人 · {robot_name}"[:256]
            return resolved
        finally:
            _close_cleanly(connection, cursor)

    def resolve_resource_display_names(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        resources: Sequence[tuple[str, str]],
    ) -> dict[tuple[str, str], str]:
        by_type: dict[str, list[str]] = {}
        for raw_type, raw_id in resources:
            rtype = raw_type.strip().lower()
            if not rtype or not raw_id:
                continue
            bucket = by_type.setdefault(rtype, [])
            if raw_id not in bucket:
                bucket.append(raw_id)

        db_types = {
            "dataset",
            "datasets",
            "dataset_version",
            "collection_task",
            "episode_delivery",
            "annotation_task",
            "continuous_recording",
            "raw_source",
            "upload_batch",
            "manual_issue",
            "account",
            "robot",
            "robot_asset",
            "project",
            "organization_project",
        }
        if not any(rtype in db_types for rtype in by_type):
            return {}

        resolved: dict[tuple[str, str], str] = {}
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            dataset_ids: list[str] = []
            for key in ("dataset", "datasets"):
                for item in by_type.get(key, ()):
                    if item not in dataset_ids:
                        dataset_ids.append(item)
            if dataset_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT dataset_id, name
                      FROM dataset_registry.datasets
                     WHERE organization_id = %s
                       AND project_id = %s
                       AND (%s::text IS NULL OR region_code = %s)
                       AND dataset_id = ANY(%s)
                    """,
                    (organization_id, project_id, region_code, region_code, dataset_ids),
                ):
                    did = str(row["dataset_id"])
                    name = _sanitize_hint(row.get("name")) or _short_id(did)
                    label = f"数据集 · {name}"[:256]
                    for key in ("dataset", "datasets"):
                        if did in by_type.get(key, ()):
                            resolved[(key, did)] = label

            version_ids = list(by_type.get("dataset_version", ()))
            unresolved_dataset_ids = [
                did
                for did in dataset_ids
                if ("dataset", did) not in resolved and ("datasets", did) not in resolved
            ]
            version_lookup = list(dict.fromkeys([*version_ids, *unresolved_dataset_ids]))
            if version_lookup:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT v.version_id, v.display_version, d.name AS dataset_name
                      FROM dataset_registry.dataset_versions AS v
                      LEFT JOIN dataset_registry.datasets AS d
                        ON d.organization_id = v.organization_id
                       AND d.project_id = v.project_id
                       AND d.region_code = v.region_code
                       AND d.dataset_id = v.dataset_id
                     WHERE v.organization_id = %s
                       AND v.project_id = %s
                       AND (%s::text IS NULL OR v.region_code = %s)
                       AND v.version_id = ANY(%s)
                    """,
                    (organization_id, project_id, region_code, region_code, version_lookup),
                ):
                    vid = str(row["version_id"])
                    dname = _sanitize_hint(row.get("dataset_name"))
                    dver = _sanitize_hint(row.get("display_version")) or _short_id(vid)
                    label = (
                        f"数据集版本 · {dname} ({dver})"
                        if dname
                        else f"数据集版本 · {dver}"
                    )[:256]
                    for key in ("dataset_version", "dataset", "datasets"):
                        if vid in by_type.get(key, ()):
                            resolved[(key, vid)] = label

            still_unresolved_datasets = [
                did
                for did in dataset_ids
                if ("dataset", did) not in resolved and ("datasets", did) not in resolved
            ]
            if still_unresolved_datasets:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT project_id, display_name
                      FROM registry.organization_projects
                     WHERE organization_id = %s
                       AND project_id = ANY(%s)
                    """,
                    (organization_id, still_unresolved_datasets),
                ):
                    pid = str(row["project_id"])
                    pname = _sanitize_hint(row.get("display_name")) or _short_id(pid)
                    label = f"数据集 · {pname}"[:256]
                    for key in ("dataset", "datasets"):
                        if pid in by_type.get(key, ()):
                            resolved[(key, pid)] = label

            task_ids = by_type.get("collection_task", ())
            if task_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT collection_task_id, name, task_code
                      FROM collection_tasks.collection_tasks
                     WHERE organization_id = %s
                       AND project_id = %s
                       AND collection_task_id = ANY(%s)
                    """,
                    (organization_id, project_id, list(task_ids)),
                ):
                    tid = str(row["collection_task_id"])
                    tname = _sanitize_hint(row.get("name"))
                    tcode = _sanitize_hint(row.get("task_code"))
                    if tname and tcode:
                        label = f"采集任务 · {tname} ({tcode})"
                    else:
                        label = f"采集任务 · {tname or tcode or _short_id(tid)}"
                    resolved[("collection_task", tid)] = label[:256]

            delivery_ids = by_type.get("episode_delivery", ())
            if delivery_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT job_id,
                           CASE
                               WHEN jsonb_typeof(plan -> 'members') = 'array'
                               THEN jsonb_array_length(plan -> 'members')
                               ELSE 0
                           END AS member_count
                      FROM episode_store.delivery_jobs
                     WHERE organization_id = %s
                       AND project_id = %s
                       AND (%s::text IS NULL OR region_code = %s)
                       AND job_id = ANY(%s)
                    """,
                    (organization_id, project_id, region_code, region_code, list(delivery_ids)),
                ):
                    jid = str(row["job_id"])
                    count = _integer(row.get("member_count") or 0, field="member_count")
                    if count > 0:
                        label = f"数据导出包 · {count} 条成片 ({_short_id(jid)})"
                    else:
                        label = f"数据导出包 · {_short_id(jid)}"
                    resolved[("episode_delivery", jid)] = label[:256]

            ann_task_ids = by_type.get("annotation_task", ())
            if ann_task_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT t.task_id, d.name AS dataset_name
                      FROM annotation.annotation_tasks AS t
                      LEFT JOIN dataset_registry.datasets AS d
                        ON d.organization_id = t.organization_id
                       AND d.project_id = t.project_id
                       AND d.region_code = t.region_code
                       AND d.dataset_id = t.dataset_id
                     WHERE t.organization_id = %s
                       AND t.project_id = %s
                       AND (%s::text IS NULL OR t.region_code = %s)
                       AND t.task_id = ANY(%s)
                    """,
                    (organization_id, project_id, region_code, region_code, list(ann_task_ids)),
                ):
                    tid = str(row["task_id"])
                    dname = _sanitize_hint(row.get("dataset_name"))
                    label = (
                        f"标注任务 · {dname} ({_short_id(tid)})"
                        if dname
                        else f"标注任务 · {_short_id(tid)}"
                    )
                    resolved[("annotation_task", tid)] = label[:256]

            rec_ids = by_type.get("continuous_recording", ())
            if rec_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT recording_id, robot_id
                      FROM ingest.continuous_recordings
                     WHERE organization_id = %s
                       AND project_id = %s
                       AND (%s::text IS NULL OR region_code = %s)
                       AND recording_id = ANY(%s)
                    """,
                    (organization_id, project_id, region_code, region_code, list(rec_ids)),
                ):
                    rid = str(row["recording_id"])
                    robot = _sanitize_hint(row.get("robot_id"))
                    label = (
                        f"连续录制 · {robot} ({_short_id(rid)})"
                        if robot
                        else f"连续录制 · {_short_id(rid)}"
                    )
                    resolved[("continuous_recording", rid)] = label[:256]

            raw_source_ids = by_type.get("raw_source", ())
            if raw_source_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT raw_source_id, source_format
                      FROM ingest.raw_sources
                     WHERE organization_id = %s
                       AND project_id = %s
                       AND (%s::text IS NULL OR region_code = %s)
                       AND raw_source_id = ANY(%s)
                    """,
                    (
                        organization_id,
                        project_id,
                        region_code,
                        region_code,
                        list(raw_source_ids),
                    ),
                ):
                    rsid = str(row["raw_source_id"])
                    fmt = _sanitize_hint(row.get("source_format"))
                    label = (
                        f"原始上传 · {fmt} ({_short_id(rsid)})"
                        if fmt
                        else f"原始上传 · {_short_id(rsid)}"
                    )
                    resolved[("raw_source", rsid)] = label[:256]

            batch_ids = by_type.get("upload_batch", ())
            if batch_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT batch_key, batch_number
                      FROM ingest.upload_batches
                     WHERE organization_id = %s
                       AND project_id = %s
                       AND (%s::text IS NULL OR region_code = %s)
                       AND batch_key = ANY(%s)
                    """,
                    (organization_id, project_id, region_code, region_code, list(batch_ids)),
                ):
                    bkey = str(row["batch_key"])
                    bnum = _sanitize_hint(row.get("batch_number"))
                    label = (
                        f"原始上传 · 批次 #{bnum}" if bnum else f"原始上传 · {_short_id(bkey)}"
                    )
                    resolved[("upload_batch", bkey)] = label[:256]

            issue_ids = by_type.get("manual_issue", ())
            if issue_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT manual_issue_id, issue_type
                      FROM manual_cleaning.manual_issues
                     WHERE organization_id = %s
                       AND project_id = %s
                       AND (%s::text IS NULL OR region_code = %s)
                       AND manual_issue_id = ANY(%s)
                    """,
                    (organization_id, project_id, region_code, region_code, list(issue_ids)),
                ):
                    iid = str(row["manual_issue_id"])
                    itype = _sanitize_hint(row.get("issue_type"))
                    label = (
                        f"问题数据 · {itype} ({_short_id(iid)})"
                        if itype
                        else f"问题数据 · {_short_id(iid)}"
                    )
                    resolved[("manual_issue", iid)] = label[:256]

            account_ids = by_type.get("account", ())
            if account_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT principal_id::text AS principal_id,
                           display_name,
                           display_username,
                           canonical_username
                      FROM access_control.accounts
                     WHERE principal_id::text = ANY(%s)
                    """,
                    (list(account_ids),),
                ):
                    aid = str(row["principal_id"])
                    uname = (
                        _sanitize_hint(row.get("display_username"))
                        or _sanitize_hint(row.get("canonical_username"))
                        or _sanitize_hint(row.get("display_name"))
                        or _short_id(aid)
                    )
                    resolved[("account", aid)] = f"账户 · {uname}"[:256]

            robot_ids: list[str] = []
            for key in ("robot", "robot_asset"):
                for item in by_type.get(key, ()):
                    if item not in robot_ids:
                        robot_ids.append(item)
            if robot_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT robot_id, display_name
                      FROM robotics.robot_assets
                     WHERE organization_id = %s
                       AND robot_id = ANY(%s)
                    """,
                    (organization_id, robot_ids),
                ):
                    rid = str(row["robot_id"])
                    rname = _sanitize_hint(row.get("display_name")) or _short_id(rid)
                    label = f"机器人 · {rname}"[:256]
                    for key in ("robot", "robot_asset"):
                        if rid in by_type.get(key, ()):
                            resolved[(key, rid)] = label

            proj_ids: list[str] = []
            for key in ("project", "organization_project"):
                for item in by_type.get(key, ()):
                    if item not in proj_ids:
                        proj_ids.append(item)
            if proj_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT project_id, display_name
                      FROM registry.organization_projects
                     WHERE organization_id = %s
                       AND project_id = ANY(%s)
                    """,
                    (organization_id, proj_ids),
                ):
                    pid = str(row["project_id"])
                    pname = _sanitize_hint(row.get("display_name")) or _short_id(pid)
                    label = f"项目 · {pname}"[:256]
                    for key in ("project", "organization_project"):
                        if pid in by_type.get(key, ()):
                            resolved[(key, pid)] = label

            return resolved
        finally:
            _close_cleanly(connection, cursor)


def _matches(
    event: AuditEventRecord,
    *,
    organization_id: str,
    project_id: str,
    region_code: str | None,
    filters: AuditQueryFilters,
    snapshot_at: datetime,
) -> bool:
    return (
        event.organization_id == organization_id
        and event.project_id == project_id
        and event.region_code == region_code
        and filters.occurred_from <= event.occurred_at < filters.occurred_to
        and event.occurred_at <= snapshot_at
        and (not filters.actor_ids or event.actor_id in filters.actor_ids)
        and (not filters.event_names or event.action in filters.event_names)
        and (not filters.resource_types or event.resource_type.upper() in filters.resource_types)
        and (filters.resource_id is None or event.resource_id == filters.resource_id)
        and (filters.request_id is None or event.request_id == filters.request_id)
        and (not filters.outcomes or _outcome(event.action) in filters.outcomes)
        and (not filters.risk_levels or _risk(event.action)[0] in filters.risk_levels)
    )


def _where(
    *,
    organization_id: str,
    project_id: str,
    region_code: str | None,
    filters: AuditQueryFilters,
    snapshot_at: datetime,
    anchor: tuple[datetime, str] | None,
    direction: str,
) -> tuple[str, tuple[object, ...]]:
    clauses = [
        "audit.organization_id = %s",
        "audit.project_id = %s",
        "audit.occurred_at >= %s",
        "audit.occurred_at < %s",
        "audit.occurred_at <= %s",
    ]
    params: list[object] = [
        organization_id,
        project_id,
        filters.occurred_from,
        filters.occurred_to,
        snapshot_at,
    ]
    if region_code is None:
        clauses.append("audit.region_code IS NULL")
    else:
        clauses.append("audit.region_code = %s")
        params.append(region_code)
    if filters.actor_ids:
        clauses.append("audit.actor_id = ANY(%s)")
        params.append(list(filters.actor_ids))
    if filters.event_names:
        clauses.append("audit.action = ANY(%s)")
        params.append(list(filters.event_names))
    if filters.resource_types:
        clauses.append("upper(audit.resource_type) = ANY(%s)")
        params.append(list(filters.resource_types))
    if filters.resource_id is not None:
        clauses.append("audit.resource_id = %s")
        params.append(filters.resource_id)
    if filters.request_id is not None:
        clauses.append("audit.request_id = %s")
        params.append(filters.request_id)
    if filters.outcomes:
        clauses.append(f"{_outcome_sql()} = ANY(%s)")
        params.append(list(filters.outcomes))
    if filters.risk_levels:
        clauses.append(f"{_risk_sql()} = ANY(%s)")
        params.append(list(filters.risk_levels))
    if anchor is not None:
        comparator = ">" if direction == "before" else "<"
        clauses.append(f"(audit.occurred_at, audit.audit_id::text) {comparator} (%s, %s)")
        params.extend(anchor)
    return "\n                   AND ".join(clauses), tuple(params)


def _outcome_sql() -> str:
    return """
    CASE
        WHEN audit.action ~ '(?:^|\\.)denied(?:$|\\.)' THEN 'DENIED'
        WHEN audit.action ~ '(?:^|\\.)rejected(?:$|\\.)' THEN 'DENIED'
        WHEN audit.action ~ '(?:^|\\.)failed(?:$|\\.)' THEN 'FAILED'
        WHEN audit.action ~ '(?:^|\\.)partial(?:$|\\.)' THEN 'PARTIAL'
        ELSE 'SUCCEEDED'
    END
    """


def _risk_sql() -> str:
    return """
    CASE
        WHEN audit.action ~
            '(credential|password|secret|access|grant|revoke|disable|delete|publish)'
            THEN 'HIGH'
        WHEN audit.action ~ '(review|submit|export|download|restore|rotate)' THEN 'MEDIUM'
        ELSE 'LOW'
    END
    """


def _outcome(action: str) -> str:
    tokens = set(action.split("."))
    if "denied" in tokens or "rejected" in tokens:
        return "DENIED"
    if "failed" in tokens:
        return "FAILED"
    if "partial" in tokens:
        return "PARTIAL"
    return "SUCCEEDED"


def _risk(action: str) -> tuple[str, tuple[str, ...]]:
    normalized = action.lower()
    if any(
        token in normalized
        for token in (
            "credential",
            "password",
            "secret",
            "access",
            "grant",
            "revoke",
            "disable",
            "delete",
            "publish",
        )
    ):
        return ("HIGH", ("PRIVILEGED_OR_DESTRUCTIVE_ACTION",))
    if any(
        token in normalized
        for token in ("review", "submit", "export", "download", "restore", "rotate")
    ):
        return ("MEDIUM", ("CONTROLLED_OPERATION",))
    return ("LOW", ())
