"""SQL predicate builders and safe detail sanitizers for audit_projection."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import datetime
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from ..repository import AuditEventRecord, AuditQueryFilters, DbApiConnection, DbApiCursor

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
    from ..repository import AuditEventRecord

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
