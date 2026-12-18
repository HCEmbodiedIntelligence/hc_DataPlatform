"""Durable command replay idempotency store sharing a storage transaction."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, TypeVar, cast

from pydantic import BaseModel

from hc_data_platform.core.context import current_request_context
from hc_data_platform.core.errors import problem
from hc_data_platform.security.idempotency import (
    IdempotencyResult,
    idempotency_conflict,
    request_fingerprint,
)

from ..models import LifecyclePolicy

if TYPE_CHECKING:
    from ..postgres import ConnectionFactory, StorageTransactionConnectionFactory

_T = TypeVar("_T")


def _idemp_row(cursor: Any, raw: Any) -> Mapping[str, Any]:
    if isinstance(raw, Mapping):
        return raw
    description = getattr(cursor, "description", None)
    columns = [column[0] for column in description]
    return dict(zip(columns, raw, strict=True))


class PostgresStorageIdempotencyStore:
    """Durable command replay sharing one transaction with policy and audit writes."""

    def __init__(
        self,
        base_connection_factory: ConnectionFactory,
        transaction_factory: StorageTransactionConnectionFactory,
        *,
        ttl: timedelta = timedelta(hours=24),
    ) -> None:
        if ttl <= timedelta(0):
            raise ValueError("idempotency TTL must be positive")
        self._base_connection_factory = base_connection_factory
        self._transaction_factory = transaction_factory
        self._ttl = ttl

    def execute(
        self,
        *,
        scope: str,
        key: str,
        payload: Any,
        action: Callable[[], _T],
    ) -> IdempotencyResult[_T]:
        if not scope or not key:
            raise ValueError("idempotency scope and key must not be empty")
        context = current_request_context()
        if context.project_id is None:
            raise problem(
                status=403,
                code="IDEMPOTENCY_SCOPE_DENIED",
                title="Idempotency scope denied",
                detail="A verified project scope is required for lifecycle commands.",
            )
        if context.organization_id is None:
            raise problem(
                status=403,
                code="IDEMPOTENCY_SCOPE_DENIED",
                title="Idempotency scope denied",
                detail="A verified organization scope is required for lifecycle commands.",
            )
        fingerprint = request_fingerprint(payload)
        now = datetime.now(timezone.utc)
        expires_at = now + self._ttl
        identity = (
            context.organization_id,
            context.project_id,
            context.region_code or "",
            scope,
            key,
        )
        connection = self._base_connection_factory()
        cursor = connection.cursor()
        try:
            cursor.execute(
                """
                INSERT INTO core.idempotency_records (
                    organization_id, project_id, region_code, scope_key, idempotency_key,
                    request_fingerprint, response_json, created_at, expires_at
                ) VALUES (%s, %s, %s, %s, %s, %s, NULL, %s, %s)
                ON CONFLICT (
                    organization_id, project_id, region_code, scope_key, idempotency_key
                )
                DO NOTHING
                """,
                (*identity, fingerprint, now, expires_at),
            )
            cursor.execute(
                """
                SELECT request_fingerprint, response_json, expires_at
                FROM core.idempotency_records
                WHERE organization_id = %s AND project_id = %s AND region_code = %s
                  AND scope_key = %s AND idempotency_key = %s
                FOR UPDATE
                """,
                identity,
            )
            raw = cursor.fetchone()
            if raw is None:
                raise problem(
                    status=403,
                    code="IDEMPOTENCY_SCOPE_DENIED",
                    title="Idempotency scope denied",
                    detail="The command record is outside the selected database scope.",
                )
            row = _idemp_row(cursor, raw)
            stored_expiry = cast(datetime, row["expires_at"])
            if stored_expiry > now:
                if str(row["request_fingerprint"]) != fingerprint:
                    raise idempotency_conflict()
                if row.get("response_json") is not None:
                    value = self._decode_response(row["response_json"])
                    connection.commit()
                    return IdempotencyResult(value=cast(_T, value), replayed=True)
            else:
                cursor.execute(
                    """
                    UPDATE core.idempotency_records
                    SET request_fingerprint = %s,
                        response_json = NULL,
                        created_at = %s,
                        expires_at = %s
                    WHERE organization_id = %s AND project_id = %s AND region_code = %s
                      AND scope_key = %s AND idempotency_key = %s
                    """,
                    (fingerprint, now, expires_at, *identity),
                )

            with self._transaction_factory.bind(connection):
                value = action()
            cursor.execute(
                """
                UPDATE core.idempotency_records
                SET response_json = %s::jsonb, expires_at = %s
                WHERE organization_id = %s AND project_id = %s AND region_code = %s
                  AND scope_key = %s AND idempotency_key = %s
                """,
                (self._encode_response(value), expires_at, *identity),
            )
            connection.commit()
            return IdempotencyResult(value=value, replayed=False)
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    @staticmethod
    def _encode_response(value: object) -> str:
        payload: dict[str, Any]
        if isinstance(value, LifecyclePolicy):
            payload = {
                "kind": "LifecyclePolicy",
                "value": value.model_dump(mode="json"),
            }
        elif isinstance(value, BaseModel):
            payload = {
                "kind": value.__class__.__name__,
                "value": value.model_dump(mode="json"),
            }
        elif value is None:
            payload = {"kind": "None", "value": None}
        else:
            payload = {"kind": "JSON", "value": value}
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)

    @staticmethod
    def _decode_response(value: object) -> object:
        payload = json.loads(value) if isinstance(value, str) else value
        if not isinstance(payload, Mapping):
            raise RuntimeError("stored lifecycle command response is malformed")
        if payload.get("kind") == "LifecyclePolicy":
            return LifecyclePolicy.model_validate(payload.get("value"))
        if payload.get("kind") == "None":
            return None
        return payload.get("value")
