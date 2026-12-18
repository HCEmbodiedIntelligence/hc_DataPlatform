"""PostgreSQL integrity, metrics, facet, and event queries for audit_projection."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import datetime

from .repository_contracts import (
    AuditEventRecord,
    AuditFacetValues,
    AuditIntegritySummary,
    AuditMetrics,
    AuditQueryFilters,
    ConnectionFactory,
    DbApiConnection,
    DbApiCursor,
)
from .sql_helpers import (
    _TIMEZONE_SET_LOCAL_SQL,
    _close_cleanly,
    _integer,
    _outcome_sql,
    _record,
    _risk_sql,
    _row,
    _where,
)


class _PostgresAuditReadMixin:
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
        with self._db() as (_, cursor):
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
        with self._db() as (_, cursor):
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
        with self._db() as (_, cursor):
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

    def get_event(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        event_id: str,
    ) -> AuditEventRecord | None:
        with self._db() as (_, cursor):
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
